"""TaskEngine：多 Flow 编排队列 + 协程并发执行（E11 / D2.2 核心，L2 支撑组件）。

形态（code-architecture.md「运行时结构」定稿 + D2.2 多 Flow 分发）：

    IntentSpec 入队（asyncio.Queue）
        → 协程消费者出队
        → FlowRegistry 按 IntentKind 分发到对应 Flow：
            - PREFETCH    → PromoteFlow(target=...)（需 copy 时走闸路径）→ READY
            - PROMOTE     → PromoteFlow(target=可选) → READY / DONE
            - MOVE        → MoveFlow（走闸路径）→ READY
            - DEMOTE      → DemoteFlow（不过传输闸）→ DONE
            - REMOVE      → ReleaseFlow(level=REMOVE)（不过传输闸）→ DONE
            - RELEASE     → ReleaseFlow(level=...)（不过传输闸）→ DONE
            - SESSION_END → SessionEndFlow（不过传输闸）→ DONE
            - DRAIN       → DrainFlow（子迁移走闸路径）→ DONE

同前缀串行化（D2.1）：
- ``_gate``（``max_concurrent``）限制全进程同时在途传输的前缀数（copy/move），
  不是前缀互斥锁。
- 同前缀并发操作的互斥由 ``ops.prefix_lock(prefix)``（基于 ``ContextVar`` 的
  可重入异步锁）提供：L2 Flow 与 L4 Backend 共享同一锁表，``KeepaliveLoop``
  的 ``sweep_once`` 同样受其保护，防止 ``exists`` / ``renew_once`` /
  ``promote`` / ``check_promote`` / ``pin(SOFT)`` 在 ``demote`` / ``remove``
  等待 lease TTL 期间续租打穿窗口。

**线程边界**：``submit_intent`` / ``submit`` / ``intent_status`` /
``intent_detail`` 是**同步方法**，供 gRPC servicer（在其线程池线程里）调用——
入队经 ``call_soon_threadsafe`` 投递到事件循环，不阻塞调用线程。其余全是协程。
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import logging
import sys
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from kvcm.api.events import EventPublisher
from kvcm.flows.demote import DemoteError, DemoteFlow
from kvcm.flows.drain import DrainError, DrainFlow, DrainMode
from kvcm.flows.move import MoveError, MoveFlow
from kvcm.flows.prefetch import PrefetchError, PrefetchFlow
from kvcm.flows.promote import PromoteError, PromoteFlow
from kvcm.flows.release import ReleaseError, ReleaseFlow, ReleaseLevel
from kvcm.flows.session_end import SessionEndError, SessionEndFlow
from kvcm.ledger import prefix_key
from kvcm.loops import KeepaliveLoop
from kvcm.ops.base import (
    AdmissionStop,
    AdmissionWait,
    KvOps,
    QueryError,
    TaskHandle,
    TaskStatus,
    UnsupportedCapabilityError,
    VerifyError,
)
from kvcm.ops.types import InstanceId, IntentInputError, Prefix

# 限速器钩子：() -> bool，False = 暂缓发起（E15 接入点，提交前询问）
RateLimiter = Callable[[], bool]

logger = logging.getLogger(__name__)


class IntentStatus(enum.Enum):
    """intent 观测态（E12 回执通道）。不另建状态存储——进程内记录，
    重启清零（调用方重新提交）。

    区分 ``READY`` 与 ``DONE``（D2 §1）：
    - ``READY``：目标实例可调度（prefetch / move / 带持有方的 promote）。
    - ``DONE``：操作已完成，但语义上无可调度 READY（demote / remove /
      release / session_end / drain / 反查不到持有方的无 target promote）。
    """

    PENDING = 1  # 排队或执行中
    READY = 2
    FAILED = 3
    DONE = 4


class IntentKind(enum.Enum):
    """TaskEngine 支持分发的 intent 类型（D2.2）。"""

    PREFETCH = "prefetch"
    PROMOTE = "promote"
    MOVE = "move"
    DEMOTE = "demote"
    REMOVE = "remove"
    RELEASE = "release"
    SESSION_END = "session_end"
    DRAIN = "drain"


@dataclass(frozen=True)
class IntentSpec:
    """统一 intent 规格：携带分发类型与各 Flow 所需参数。"""

    kind: IntentKind
    prefix: Prefix | None = None
    prefixes: tuple[Prefix, ...] = ()
    target: InstanceId | None = None
    source: InstanceId | None = None
    force: bool = False
    release_level: ReleaseLevel = ReleaseLevel.REMOVE
    drain_mode: DrainMode = DrainMode.MOVE
    grace_period_s: float = 0.0
    fallback_to_soft: bool = False
    fail_fast: bool = False
    wait_lease_s: float | None = None
    poll_s: float = 0.5
    timeout_s: float | None = 120.0

    @classmethod
    def prefetch(
        cls,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.PREFETCH,
            prefix=prefix,
            target=target,
            poll_s=poll_s,
            timeout_s=timeout_s,
        )

    @classmethod
    def promote(
        cls,
        prefix: Prefix,
        *,
        target: InstanceId | None = None,
        poll_s: float = 0.5,
        timeout_s: float = 30.0,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.PROMOTE,
            prefix=prefix,
            target=target,
            poll_s=poll_s,
            timeout_s=timeout_s,
        )

    @classmethod
    def move(
        cls,
        prefix: Prefix,
        target: InstanceId,
        source: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.MOVE,
            prefix=prefix,
            target=target,
            source=source,
            poll_s=poll_s,
            timeout_s=timeout_s,
        )

    @classmethod
    def demote(
        cls,
        prefix: Prefix,
        *,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.DEMOTE,
            prefix=prefix,
            poll_s=poll_s,
            timeout_s=timeout_s,
            wait_lease_s=wait_lease_s,
        )

    @classmethod
    def remove(
        cls,
        prefix: Prefix,
        *,
        force: bool = False,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.REMOVE,
            prefix=prefix,
            force=force,
            release_level=ReleaseLevel.REMOVE,
            poll_s=poll_s,
            timeout_s=timeout_s,
            wait_lease_s=wait_lease_s,
        )

    @classmethod
    def release(
        cls,
        prefix: Prefix,
        *,
        level: ReleaseLevel = ReleaseLevel.REMOVE,
        force: bool = False,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.RELEASE,
            prefix=prefix,
            release_level=level,
            force=force,
            poll_s=poll_s,
            timeout_s=timeout_s,
            wait_lease_s=wait_lease_s,
        )

    @classmethod
    def session_end(
        cls,
        prefixes: tuple[Prefix, ...] | list[Prefix] | Prefix,
        *,
        level: ReleaseLevel = ReleaseLevel.DEMOTE,
        force: bool = False,
        fallback_to_soft: bool = False,
        fail_fast: bool = False,
        poll_s: float = 0.5,
        timeout_s: float | None = None,
        wait_lease_s: float | None = None,
    ) -> IntentSpec:
        items = (prefixes,) if isinstance(prefixes, Prefix) else tuple(prefixes)
        return cls(
            kind=IntentKind.SESSION_END,
            prefixes=items,
            release_level=level,
            force=force,
            fallback_to_soft=fallback_to_soft,
            fail_fast=fail_fast,
            poll_s=poll_s,
            timeout_s=timeout_s,
            wait_lease_s=wait_lease_s,
        )

    @classmethod
    def drain(
        cls,
        source: InstanceId,
        prefixes: tuple[Prefix, ...] | list[Prefix],
        target: InstanceId,
        *,
        mode: DrainMode = DrainMode.MOVE,
        grace_period_s: float = 0.0,
        fail_fast: bool = False,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> IntentSpec:
        return cls(
            kind=IntentKind.DRAIN,
            source=source,
            prefixes=tuple(prefixes),
            target=target,
            drain_mode=mode,
            grace_period_s=grace_period_s,
            fail_fast=fail_fast,
            poll_s=poll_s,
            timeout_s=timeout_s,
        )


FlowHandler = Callable[[IntentSpec], Awaitable[IntentStatus]]


class FlowRegistry:
    """IntentKind → FlowHandler 分发表（D2.2）。"""

    def __init__(self) -> None:
        self._handlers: dict[IntentKind, FlowHandler] = {}

    def register(self, kind: IntentKind, handler: FlowHandler) -> None:
        self._handlers[kind] = handler

    def get(self, kind: IntentKind) -> FlowHandler:
        handler = self._handlers.get(kind)
        if handler is None:
            raise IntentInputError(f"unsupported intent kind: {kind.value}")
        return handler

    def kinds(self) -> tuple[IntentKind, ...]:
        return tuple(self._handlers.keys())


def intent_id_of(prefix: Prefix, target: InstanceId) -> str:
    """预热 intent 幂等键（D1 §4：前缀 × 目标实例）。"""
    return f"{prefix_key(prefix)}|{target}"


def _prefixes_digest(prefixes: tuple[Prefix, ...]) -> str:
    joined = ",".join(prefix_key(p) for p in prefixes)
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def intent_id_of_spec(spec: IntentSpec) -> str:
    """按操作语义生成幂等键；PREFETCH 严格沿用 ``intent_id_of`` 保持兼容。"""
    if spec.kind is IntentKind.PREFETCH:
        if spec.prefix is None or spec.target is None:
            raise IntentInputError("prefetch intent requires prefix and target")
        return intent_id_of(spec.prefix, spec.target)
    if spec.kind is IntentKind.PROMOTE:
        if spec.prefix is None:
            raise IntentInputError("promote intent requires prefix")
        tgt = "" if spec.target is None else str(spec.target)
        return f"promote|{prefix_key(spec.prefix)}|{tgt}"
    if spec.kind is IntentKind.MOVE:
        if spec.prefix is None or spec.target is None or spec.source is None:
            raise IntentInputError("move intent requires prefix, source, and target")
        return f"move|{prefix_key(spec.prefix)}|{spec.source}->{spec.target}"
    if spec.kind is IntentKind.DEMOTE:
        if spec.prefix is None:
            raise IntentInputError("demote intent requires prefix")
        return f"demote|{prefix_key(spec.prefix)}"
    if spec.kind is IntentKind.REMOVE:
        if spec.prefix is None:
            raise IntentInputError("remove intent requires prefix")
        return f"remove|{prefix_key(spec.prefix)}|force={int(spec.force)}"
    if spec.kind is IntentKind.RELEASE:
        if spec.prefix is None:
            raise IntentInputError("release intent requires prefix")
        return (
            f"release|{spec.release_level.value}|"
            f"{prefix_key(spec.prefix)}|force={int(spec.force)}"
        )
    if spec.kind is IntentKind.SESSION_END:
        items = (
            spec.prefixes
            if spec.prefixes
            else ((spec.prefix,) if spec.prefix is not None else ())
        )
        return (
            f"session_end|{spec.release_level.value}|"
            f"{_prefixes_digest(items)}"
        )
    if spec.kind is IntentKind.DRAIN:
        if spec.source is None or spec.target is None:
            raise IntentInputError("drain intent requires source and target")
        return (
            f"drain|{spec.drain_mode.value}|{spec.source}->{spec.target}|"
            f"{_prefixes_digest(spec.prefixes)}"
        )
    raise IntentInputError(f"unsupported intent kind: {spec.kind}")


@dataclass
class _IntentRecord:
    """一次 intent 的执行记录（进程内，只在途用它）。

    进终态后会被换成 `_Finished`（只剩 intent_id / status / detail），
    大字段（`prefix` 里的 token 序列）随之释放。
    """

    intent_id: str
    prefix: Prefix | None
    target: InstanceId | None
    poll_s: float
    timeout_s: float | None
    status: IntentStatus = IntentStatus.PENDING
    detail: str = ""
    # 是否已投进队列（区分 submit_intent 刚建的占位与已在途）
    queued: bool = False
    spec: IntentSpec | None = None

    def to_spec(self) -> IntentSpec:
        if self.spec is not None:
            return self.spec
        return IntentSpec.prefetch(
            self.prefix,  # type: ignore[arg-type]
            self.target,  # type: ignore[arg-type]
            poll_s=self.poll_s,
            timeout_s=120.0 if self.timeout_s is None else self.timeout_s,
        )


@dataclass(frozen=True)
class _Finished:
    """终态回执（瘦记录）。"""

    intent_id: str
    status: IntentStatus
    detail: str = ""


_BUSINESS_ERRORS = (
    PromoteError,
    PrefetchError,
    MoveError,
    DemoteError,
    ReleaseError,
    SessionEndError,
    DrainError,
    QueryError,
    IntentInputError,
    UnsupportedCapabilityError,
)


class TaskEngine:
    """多 Flow 协程执行引擎（intent 队列 + 前缀传输闸 + FlowRegistry 分发）。"""

    def __init__(
        self,
        ops: KvOps,
        *,
        keepalive: KeepaliveLoop | None = None,
        max_concurrent: int = 4,
        limiter: RateLimiter | None = None,
        queue_size: int = 0,
        consumer_count: int | None = None,
        finished_max: int = 25600,
        events: EventPublisher | None = None,
    ) -> None:
        if max_concurrent <= 0:
            raise ValueError("max_concurrent must be positive")
        self._ops = ops
        self._flow = PrefetchFlow(ops)
        self._move_flow = MoveFlow(ops)
        self._demote_flow = DemoteFlow(ops)
        self._release_flow = ReleaseFlow(ops)
        self._session_end_flow = SessionEndFlow(ops)
        # 闸只包 copy/move：注入带闸回调
        self._promote = PromoteFlow(ops, prefetch=self._gated_prefetch)
        self._drain_flow = DrainFlow(
            ops,
            move_fn=self._gated_drain_move,
            prefetch_fn=self._gated_drain_prefetch,
        )
        self._keepalive = keepalive
        self._events = events
        self._limiter = limiter
        self._queue_maxsize = queue_size
        self._max_concurrent = max_concurrent
        self._queue_obj: asyncio.Queue[_IntentRecord] | None = None
        self._gate_obj: asyncio.Semaphore | None = None
        # 只存在途（PENDING）。这是去重表：同键有 PENDING 记录就返回既有
        # id 不重复执行——淘汰 PENDING 会让同键执行两次，所以永不淘汰，终态即移走。
        self._records: dict[str, _IntentRecord] = {}
        # 终态回执：有界表（按插入顺序淘汰最旧的）。查表与淘汰都是 O(1)。
        self._finished: OrderedDict[str, _Finished] = OrderedDict()
        self._finished_max = max(1, finished_max)
        self._accepting = True
        self._programming_errors = 0
        self._consumers: list[asyncio.Task] = []
        self._recover_tasks: list[asyncio.Task] = []
        self._consumer_count = consumer_count or max(16, max_concurrent * 4)
        self._loop: asyncio.AbstractEventLoop | None = None

        self._registry = FlowRegistry()
        self._register_builtin_flows()

    def _register_builtin_flows(self) -> None:
        self._registry.register(IntentKind.PREFETCH, self._handle_prefetch)
        self._registry.register(IntentKind.PROMOTE, self._handle_promote)
        self._registry.register(IntentKind.MOVE, self._handle_move)
        self._registry.register(IntentKind.DEMOTE, self._handle_demote)
        self._registry.register(IntentKind.REMOVE, self._handle_remove)
        self._registry.register(IntentKind.RELEASE, self._handle_release)
        self._registry.register(IntentKind.SESSION_END, self._handle_session_end)
        self._registry.register(IntentKind.DRAIN, self._handle_drain)

    @property
    def registry(self) -> FlowRegistry:
        return self._registry

    def register_flow(self, kind: IntentKind, handler: FlowHandler) -> None:
        """注册或替换某类 IntentKind 对应的执行处理器。"""
        self._registry.register(kind, handler)

    @property
    def _queue(self) -> asyncio.Queue[_IntentRecord]:
        if self._queue_obj is None:
            self._queue_obj = asyncio.Queue(maxsize=self._queue_maxsize)
        return self._queue_obj

    @property
    def _gate(self) -> asyncio.Semaphore:
        if self._gate_obj is None:
            self._gate_obj = asyncio.Semaphore(self._max_concurrent)
        return self._gate_obj

    # ------------------------------------------------------------------
    # 生命周期（由 daemon 在事件循环内调用）
    # ------------------------------------------------------------------

    def start(self) -> None:
        """启动协程消费者。必须在事件循环内调用（daemon 的 async main）。"""
        self._loop = asyncio.get_running_loop()
        _ = self._queue
        _ = self._gate
        for i in range(self._consumer_count):
            self._consumers.append(
                asyncio.create_task(self._consume_loop(), name=f"kvcm-consumer-{i}")
            )

    async def shutdown(self, *, timeout_s: float = 5.0) -> None:
        """优雅退出：停收 → 取消协程 → 有界等待协程退出。"""
        self._accepting = False
        targets = list(self._consumers) + list(self._recover_tasks)
        for t in targets:
            t.cancel()
        if targets:
            await asyncio.wait(targets, timeout=timeout_s)
        self._consumers.clear()
        self._recover_tasks.clear()
        self._fail_never_started()
        for rec in list(self._records.values()):
            if rec.status is IntentStatus.PENDING and not rec.queued:
                self._finish(
                    rec, IntentStatus.FAILED, "cancelled (shutdown, never started)"
                )
        if self._events is not None:
            self._events.shutdown()

    # ------------------------------------------------------------------
    # intent 入口（同步，供 gRPC servicer 线程或控制面调用）
    # ------------------------------------------------------------------

    def submit_intent(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> str:
        """幂等提交预热 intent，返回幂等键（intent_id）。"""
        return self.submit(
            IntentSpec.prefetch(
                prefix, target, poll_s=poll_s, timeout_s=timeout_s
            )
        )

    def submit(self, spec: IntentSpec) -> str:
        """通用幂等提交入口：按 ``IntentSpec.kind`` 分发到对应 Flow。

        线程安全：可从任意线程调用（经 ``call_soon_threadsafe`` 入队）。
        """
        if not self._accepting:
            raise RuntimeError("task engine is shutting down")
        loop = self._loop
        if loop is None:
            raise RuntimeError("task engine not started (call start() first)")
        # 提前校验 kind 已注册及必填字段完整
        self._registry.get(spec.kind)
        key = intent_id_of_spec(spec)
        rec = _IntentRecord(
            intent_id=key,
            prefix=spec.prefix,
            target=spec.target,
            poll_s=spec.poll_s,
            timeout_s=spec.timeout_s,
            spec=spec,
        )
        # `setdefault` 是一次原子插入：槽里已有记录时返回它，自己的写不生效。
        if self._records.setdefault(key, rec) is not rec:
            return key
        loop.call_soon_threadsafe(self._admit_spec, key, spec)
        return key

    def _admit(
        self,
        key: str,
        prefix: Prefix,
        target: InstanceId,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """向后兼容旧签名：按 PREFETCH 规格入队。"""
        spec = IntentSpec.prefetch(
            prefix, target, poll_s=poll_s, timeout_s=timeout_s
        )
        self._admit_spec(key, spec)

    def _admit_spec(self, key: str, spec: IntentSpec) -> None:
        """在事件循环线程内做去重判定与入队（submit 的投递目标）。"""
        if not self._accepting:
            rec = self._records.get(key)
            if rec is None:
                rec = _IntentRecord(
                    intent_id=key,
                    prefix=spec.prefix,
                    target=spec.target,
                    poll_s=spec.poll_s,
                    timeout_s=spec.timeout_s,
                    spec=spec,
                )
                if self._records.setdefault(key, rec) is not rec:
                    return
            if rec.queued or rec.status is not IntentStatus.PENDING:
                return
            self._finish(
                rec, IntentStatus.FAILED, "cancelled (shutdown, never started)"
            )
            return
        rec = self._records.get(key)
        if rec is None:
            rec = _IntentRecord(
                intent_id=key,
                prefix=spec.prefix,
                target=spec.target,
                poll_s=spec.poll_s,
                timeout_s=spec.timeout_s,
                spec=spec,
            )
            if self._records.setdefault(key, rec) is not rec:
                return
            rec.queued = True
        elif rec.queued:
            return
        else:
            rec.queued = True
        try:
            self._queue.put_nowait(rec)
        except asyncio.QueueFull:
            self._finish(rec, IntentStatus.FAILED, "rejected (queue full)")

    def _finish(
        self, rec: _IntentRecord, status: IntentStatus, detail: str = ""
    ) -> None:
        """置终态：从在途表移走，换成瘦记录放进终态环。"""
        if self._records.get(rec.intent_id) is not rec:
            return
        if rec.status is not IntentStatus.PENDING:
            return
        rec.status = status
        rec.detail = detail
        self._finished[rec.intent_id] = _Finished(
            intent_id=rec.intent_id, status=status, detail=detail
        )
        self._finished.move_to_end(rec.intent_id)
        while len(self._finished) > self._finished_max:
            self._finished.popitem(last=False)
        del self._records[rec.intent_id]

    def intent_status(self, intent_id: str) -> IntentStatus | None:
        """查询 intent 执行状态（回执通道）。None = 未知 intent_id。"""
        rec = self._records.get(intent_id)
        if rec is not None:
            return rec.status
        fin = self._finished.get(intent_id)
        return fin.status if fin is not None else None

    def intent_detail(self, intent_id: str) -> str:
        """失败原因（回执 detail）：终态 FAILED 时返回异常文本，其余空串。"""
        rec = self._records.get(intent_id)
        if rec is not None:
            return rec.detail
        fin = self._finished.get(intent_id)
        return fin.detail if fin is not None else ""

    # ------------------------------------------------------------------
    # 直接调用（脚本 / 调试 / 测试）
    # ------------------------------------------------------------------

    async def run_once(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float = 0.5,
        timeout_s: float = 120.0,
    ) -> None:
        """直接执行一次预热 intent（不排队、不记账；脚本与测试用）。"""
        await self.run_spec(
            IntentSpec.prefetch(
                prefix, target, poll_s=poll_s, timeout_s=timeout_s
            )
        )

    async def run_spec(self, spec: IntentSpec) -> IntentStatus:
        """直接按 FlowRegistry 分发执行一次任意 IntentSpec。"""
        handler = self._registry.get(spec.kind)
        return await handler(spec)

    async def track(
        self,
        handle: TaskHandle,
        *,
        poll_s: float = 1.0,
        timeout_s: float = 300.0,
    ) -> None:
        """rebuild 恢复的 handle 收编：只轮询到终态（不重跑流程）。"""
        await self._track(handle, poll_s, timeout_s)

    def track_in_background(
        self, handle: TaskHandle, *, poll_s: float = 1.0, timeout_s: float = 300.0
    ) -> None:
        """起一个后台 task 收编恢复的 handle，并登记供 shutdown 取消/等待。"""
        t = asyncio.create_task(
            self._track(handle, poll_s, timeout_s), name="kvcm-recover"
        )
        self._recover_tasks.append(t)

    # ------------------------------------------------------------------
    # 消费者主循环
    # ------------------------------------------------------------------

    async def _consume_loop(self) -> None:
        """消费者：出队 → FlowRegistry 分发 → 记终态。"""
        while True:
            rec = await self._queue.get()
            try:
                status = await self.run_spec(rec.to_spec())
                self._finish(rec, status)
                self._programming_errors = 0
            except asyncio.CancelledError:
                self._finish(rec, IntentStatus.FAILED, "cancelled (shutdown)")
                raise
            except _BUSINESS_ERRORS as e:
                self._programming_errors = 0
                self._finish(rec, IntentStatus.FAILED, f"{type(e).__name__}: {e}"[:500])
            except Exception as e:
                self._finish(rec, IntentStatus.FAILED, f"{type(e).__name__}: {e}"[:500])
                self._programming_errors += 1
                current = asyncio.current_task()
                others_done = all(
                    t.done() for t in self._consumers if t is not current
                )
                if self._programming_errors >= 3 or others_done:
                    self._accepting = False
                    print(
                        "[kvcm] consumer exiting on programming error, "
                        "no longer accepting intents: "
                        f"{type(e).__name__}: {e}",
                        file=sys.stderr,
                    )
                    sys.stderr.flush()
                    self._fail_never_started()
                raise
            finally:
                self._queue.task_done()

    def _fail_never_started(self) -> None:
        while True:
            try:
                rec = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                self._finish(
                    rec, IntentStatus.FAILED, "cancelled (shutdown, never started)"
                )
            finally:
                self._queue.task_done()

    # ------------------------------------------------------------------
    # 内置 Flow 处理器
    # ------------------------------------------------------------------

    async def _handle_prefetch(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None or spec.target is None:
            raise IntentInputError("prefetch intent requires prefix and target")
        timeout_s = 120.0 if spec.timeout_s is None else spec.timeout_s
        await self._run_intent(spec.prefix, spec.target, spec.poll_s, timeout_s)
        return IntentStatus.READY

    async def _handle_promote(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None:
            raise IntentInputError("promote intent requires prefix")
        timeout_s = 30.0 if spec.timeout_s is None else spec.timeout_s
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(spec.prefix, timeout_s=timeout_s):
                await self._throttle()
                if not await self._ops.exists(spec.prefix):
                    raise PromoteError("prefix not fully in pool — 没有可提回的副本")
                remaining = max(0.0, deadline - time.monotonic())
                result = await self._promote.run_after_exists(
                    spec.prefix,
                    target=spec.target,
                    poll_s=spec.poll_s,
                    timeout_s=remaining,
                )
                if result.ready and result.instance is not None:
                    await self._on_ready(spec.prefix, result.instance)
                    return IntentStatus.READY
                if spec.target is not None:
                    raise PromoteError(
                        f"promote finished but not schedulable on target={spec.target}"
                    )
                return IntentStatus.DONE
        except TimeoutError:
            raise PromoteError(
                f"promote timeout after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def _handle_move(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None or spec.target is None or spec.source is None:
            raise IntentInputError("move intent requires prefix, source, and target")
        if spec.source == spec.target:
            raise IntentInputError(
                f"move source and target must differ (instance={spec.source})"
            )
        timeout_s = 120.0 if spec.timeout_s is None else spec.timeout_s
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(spec.prefix, timeout_s=timeout_s):
                await self._throttle()
                if not await self._ops.exists(spec.prefix):
                    raise MoveError("prefix not fully in pool — 没有可搬迁的副本")
                remaining = max(0.0, deadline - time.monotonic())
                await self._wait_then_run_op(
                    spec.prefix,
                    spec.target,
                    poll_s=spec.poll_s,
                    timeout_s=remaining,
                    op_label="move",
                    error_cls=MoveError,
                    run_after_exists=lambda left: self._move_flow.run_after_exists(
                        spec.prefix,  # type: ignore[arg-type]
                        spec.target,  # type: ignore[arg-type]
                        spec.source,  # type: ignore[arg-type]
                        poll_s=spec.poll_s,
                        timeout_s=left,
                    ),
                )
                await self._on_ready(spec.prefix, spec.target)
                return IntentStatus.READY
        except TimeoutError:
            raise MoveError(
                f"move not READY after {timeout_s}s (waiting prefix lock)"
            ) from None

    async def _handle_demote(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None:
            raise IntentInputError("demote intent requires prefix")
        await self._demote_flow.run(
            spec.prefix,
            poll_s=spec.poll_s,
            timeout_s=spec.timeout_s,
            wait_lease_s=spec.wait_lease_s,
        )
        return IntentStatus.DONE

    async def _handle_remove(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None:
            raise IntentInputError("remove intent requires prefix")
        await self._release_flow.run(
            spec.prefix,
            level=ReleaseLevel.REMOVE,
            force=spec.force,
            poll_s=spec.poll_s,
            timeout_s=spec.timeout_s,
            wait_lease_s=spec.wait_lease_s,
        )
        return IntentStatus.DONE

    async def _handle_release(self, spec: IntentSpec) -> IntentStatus:
        if spec.prefix is None:
            raise IntentInputError("release intent requires prefix")
        await self._release_flow.run(
            spec.prefix,
            level=spec.release_level,
            force=spec.force,
            poll_s=spec.poll_s,
            timeout_s=spec.timeout_s,
            wait_lease_s=spec.wait_lease_s,
        )
        return IntentStatus.DONE

    async def _handle_session_end(self, spec: IntentSpec) -> IntentStatus:
        items = (
            spec.prefixes
            if spec.prefixes
            else ((spec.prefix,) if spec.prefix is not None else ())
        )
        await self._session_end_flow.run(
            items,
            level=spec.release_level,
            force=spec.force,
            fallback_to_soft=spec.fallback_to_soft,
            fail_fast=spec.fail_fast,
            poll_s=spec.poll_s,
            timeout_s=spec.timeout_s,
            wait_lease_s=spec.wait_lease_s,
        )
        return IntentStatus.DONE

    async def _handle_drain(self, spec: IntentSpec) -> IntentStatus:
        if spec.source is None or spec.target is None:
            raise IntentInputError("drain intent requires source and target")
        timeout_s = 120.0 if spec.timeout_s is None else spec.timeout_s
        await self._drain_flow.run(
            spec.source,
            spec.prefixes,
            spec.target,
            mode=spec.drain_mode,
            grace_period_s=spec.grace_period_s,
            fail_fast=spec.fail_fast,
            poll_s=spec.poll_s,
            timeout_s=timeout_s,
        )
        return IntentStatus.DONE

    # ------------------------------------------------------------------
    # 闸路径与既有内部钩子
    # ------------------------------------------------------------------

    async def _gated_prefetch(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """供 PromoteFlow 注入：闸外等段空间 → 过前缀闸 → PrefetchFlow。"""
        await self._wait_then_run(prefix, target, poll_s, timeout_s)

    async def _gated_drain_move(
        self,
        prefix: Prefix,
        target: InstanceId,
        source: InstanceId,
        *,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """供 DrainFlow(MOVE) 注入：单前缀持前缀锁 + 过传输闸 + READY 补发。"""
        await self._handle_move(
            IntentSpec.move(
                prefix, target, source, poll_s=poll_s, timeout_s=timeout_s
            )
        )

    async def _gated_drain_prefetch(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """供 DrainFlow(COPY) 注入：单前缀持前缀锁 + 过传输闸 + READY 补发。"""
        await self._run_intent(prefix, target, poll_s, timeout_s)

    async def _run_intent(
        self,
        prefix: Prefix,
        target: InstanceId,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """PromoteFlow(target=…)。全过程持 ``prefix_lock(prefix)``；闸仅包 copy。"""
        deadline = time.monotonic() + timeout_s
        try:
            async with self._ops.prefix_lock(prefix, timeout_s=timeout_s):
                await self._throttle()
                if not await self._ops.exists(prefix):
                    raise PrefetchError(
                        "prefix not fully in pool — warm 未覆盖该前缀、key 口径与引擎漂移，"
                        "或异构前提未满足（源引擎未开 tp_mismatch / PEER_TP_SIZE 两端错位，"
                        "则 effective 空间 key 全 miss）"
                    )
                remaining = max(0.0, deadline - time.monotonic())
                result = await self._promote.run_after_exists(
                    prefix,
                    target=target,
                    poll_s=poll_s,
                    timeout_s=remaining,
                )
                if not result.ready:
                    raise PromoteError(
                        f"promote finished but not schedulable on target={target}"
                    )
                await self._on_ready(prefix, target)
        except TimeoutError:
            raise PrefetchError(
                f"prefetch stopped before submit after {timeout_s}s "
                "(waiting prefix lock)"
            ) from None

    async def _wait_then_run(
        self,
        prefix: Prefix,
        target: InstanceId,
        poll_s: float,
        timeout_s: float,
    ) -> None:
        """copy 闸路径：闸外等到放得下，再进闸提交并轮询。"""
        await self._wait_then_run_op(
            prefix,
            target,
            poll_s=poll_s,
            timeout_s=timeout_s,
            op_label="prefetch",
            error_cls=PrefetchError,
            run_after_exists=lambda left: self._flow.run_after_exists(
                prefix,
                target,
                poll_s=poll_s,
                timeout_s=left,
            ),
        )

    async def _wait_then_run_op(
        self,
        prefix: Prefix,
        target: InstanceId,
        *,
        poll_s: float,
        timeout_s: float,
        op_label: str,
        error_cls: type[RuntimeError],
        run_after_exists: Callable[[float], Awaitable[object]],
    ) -> None:
        """通用闸路径（copy / move 共用）：闸外等段剩余 → 过前缀闸 → 提交与轮询。"""
        deadline = time.monotonic() + timeout_s
        token = self._ops.open_segment_budget()

        def _stopped() -> RuntimeError:
            return error_cls(
                f"{op_label} stopped before submit after {timeout_s}s"
            )

        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise _stopped()
                try:
                    await self._ops.check_segment_room(
                        prefix, target, timeout_s=left
                    )
                except QueryError:
                    if deadline - time.monotonic() <= 0:
                        raise _stopped() from None
                    raise
                except AdmissionWait:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise _stopped()
                    await asyncio.sleep(min(0.5, left))
                    continue
                except AdmissionStop as e:
                    raise error_cls(
                        f"segment missing, {op_label} stopped: {e}"
                    ) from e
                left = deadline - time.monotonic()
                if left <= 0:
                    raise _stopped()
                try:
                    await asyncio.wait_for(self._gate.acquire(), timeout=left)
                except asyncio.TimeoutError:
                    raise _stopped() from None
                try:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise _stopped()
                    await run_after_exists(left)
                except AdmissionWait:
                    continue
                except AdmissionStop as e:
                    raise error_cls(
                        f"segment missing, {op_label} stopped: {e}"
                    ) from e
                else:
                    return
                finally:
                    self._gate.release()
        finally:
            self._ops.close_segment_budget(token)

    async def _track(self, handle: TaskHandle, poll_s: float, timeout_s: float) -> None:
        """轮询恢复的句柄到终态。不占传输闸（已知窗口），但持前缀锁防并发打穿。"""
        prefix = self._ops.prefix_of(handle)
        target_of = getattr(self._ops, "target_of", None)
        target = target_of(handle) if target_of is not None else None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        try:
            if prefix is not None:
                async with self._ops.prefix_lock(prefix):
                    await self._track_loop(
                        handle, prefix, target, loop, deadline, poll_s
                    )
            else:
                await self._track_loop(
                    handle, prefix, target, loop, deadline, poll_s
                )
        except asyncio.CancelledError:
            try:
                await self._ops.abandon(handle)
            except KeyError:
                pass
            raise

    async def _track_loop(self, handle, prefix, target, loop, deadline, poll_s):
        while True:
            try:
                status = await self._ops.query_task(handle)
            except QueryError:
                status = None
            except VerifyError:
                return
            except KeyError:
                return
            if status in (TaskStatus.READY, TaskStatus.FAILED):
                if status is TaskStatus.READY:
                    await self._on_ready(prefix, target)
                return
            if loop.time() >= deadline:
                await self._ops.abandon(handle)
                return
            await asyncio.sleep(poll_s)

    async def _on_ready(
        self, prefix: Prefix | None, target: InstanceId | None
    ) -> None:
        """第一次看到副本 READY：等保活落账，再补发一条 BlockStored。"""
        if prefix is not None and self._keepalive is not None:
            await_reg = getattr(self._keepalive, "register_await", None)
            if await_reg is not None:
                await await_reg(prefix)
            else:
                self._keepalive.register(prefix)
        if self._events is None or prefix is None or target is None:
            return
        try:
            self._events.publish_block_stored(prefix, target)
        except Exception:
            logger.exception(
                "kvcm 补发 BlockStored 失败 target=%s（预热仍成功）", target
            )

    async def _throttle(self) -> None:
        """限速器钩子（E15 接入点）：False = 等下一轮再试。"""
        while self._limiter is not None and not self._limiter():
            await asyncio.sleep(0.5)
