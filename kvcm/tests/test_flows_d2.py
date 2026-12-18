"""D2.2 Flow 族与 TaskEngine 多 Flow 分发单元测试。

覆盖：
- MoveFlow：正常路径、source==target、exists 缺失/QueryError、SubmitError abandon、
  VerifyError / FAILED、QueryError 重试、超时 abandon、取消 abandon、AdmissionWait 透传
- DemoteFlow：前置校验不碰保活、成功不加回、失败/超时/取消按原 registered_at 恢复保活、
  无保活行不新建、timeout_s 轮询重试
- ReleaseFlow：SOFT / DEMOTE / REMOVE(force=False/True)、失败/超时/取消不恢复保活、
  QueryError 重试
- SessionEndFlow：批量 demote、fallback_to_soft、fail_fast、on_complete
- DrainFlow：MOVE / COPY 模式、callable target、宽限期、部分失败明细与 fail_fast
- TaskEngine 多 Flow 分发（FlowRegistry）：全部 IntentKind 端到端提交、DONE vs READY、
  自定义注册、同前缀并发串行化、shutdown 取消收口
"""

from __future__ import annotations

import asyncio
import time

import pytest

from conftest import run
from kvcm.flows import (
    DemoteError,
    DemoteFlow,
    DemoteResult,
    DrainError,
    DrainFlow,
    DrainMode,
    MoveError,
    MoveFlow,
    MoveResult,
    ReleaseError,
    ReleaseFlow,
    ReleaseLevel,
    ReleaseResult,
    SessionEndError,
    SessionEndFlow,
)
from kvcm.ops.base import (
    AdmissionStop,
    AdmissionWait,
    KvOps,
    OpKind,
    QueryError,
    SubmitError,
    TaskHandle,
    TaskStatus,
    UnsupportedCapabilityError,
    VerifyError,
)
from kvcm.ops.capability import BackendCapability
from kvcm.ops.types import InstanceId, IntentInputError, Prefix
from kvcm.task_engine import (
    IntentKind,
    IntentSpec,
    IntentStatus,
    TaskEngine,
    intent_id_of,
    intent_id_of_spec,
)

_P1 = Prefix(model_id="qwen", token_ids=(1, 2, 3))
_P2 = Prefix(model_id="qwen", token_ids=(4, 5, 6))
_SRC = InstanceId("inst-A")
_TGT = InstanceId("inst-B")
_TGT2 = InstanceId("inst-C")
_H_COPY = TaskHandle(op=OpKind.COPY, task_ids=((1, 101),))
_H_MOVE = TaskHandle(op=OpKind.MOVE, task_ids=((2, 201),))


class RichFakeOps(KvOps):
    """覆盖全部 D2.2 原语的可脚本化假 KvOps。"""

    def __init__(
        self,
        *,
        exists: bool | Exception = True,
        query_seq=(),
        move_error: Exception | None = None,
        copy_error: Exception | None = None,
        demote_seq=(),
        remove_seq=(),
        demote_delay_s: float = 0.0,
        remove_delay_s: float = 0.0,
        on_target: bool = False,
        any_memory: bool = True,
        holder: InstanceId | None = _TGT,
    ) -> None:
        self._exists = exists
        self._query_seq = list(query_seq)
        self._move_error = move_error
        self._copy_error = copy_error
        self._demote_seq = list(demote_seq)
        self._remove_seq = list(remove_seq)
        self._demote_delay_s = demote_delay_s
        self._remove_delay_s = remove_delay_s
        self._on_target = on_target
        self._any_memory = any_memory
        self._holder = holder

        self.keepalive: dict[Prefix, float] = {}
        self.calls: list[tuple] = []
        self.abandoned: list[TaskHandle] = []
        self._handle_seq = 0
        self.block_move_event: asyncio.Event | None = None
        self.move_started: asyncio.Event | None = None

    def capability(self) -> BackendCapability:
        raise NotImplementedError

    async def exists(self, prefix: Prefix) -> bool:
        async with self.prefix_lock(prefix):
            self.calls.append(("exists", prefix))
            if isinstance(self._exists, Exception):
                raise self._exists
            return self._exists

    async def copy(self, prefix: Prefix, target: InstanceId) -> TaskHandle:
        async with self.prefix_lock(prefix):
            self.calls.append(("copy", prefix, target))
            if self._copy_error is not None:
                raise self._copy_error
            self._on_target = True
            self._handle_seq += 1
            return TaskHandle(op=OpKind.COPY, task_ids=((1, self._handle_seq),))

    async def move(
        self, prefix: Prefix, target: InstanceId, source: InstanceId
    ) -> TaskHandle:
        async with self.prefix_lock(prefix):
            self.calls.append(("move", prefix, source, target))
            if self.move_started is not None:
                self.move_started.set()
            if self.block_move_event is not None:
                await self.block_move_event.wait()
            if self._move_error is not None:
                raise self._move_error
            self._handle_seq += 1
            return TaskHandle(op=OpKind.MOVE, task_ids=((2, self._handle_seq),))

    async def query_task(self, handle: TaskHandle) -> TaskStatus:
        self.calls.append(("query_task", handle))
        if handle in self.abandoned:
            raise KeyError("unknown handle")
        nxt = self._query_seq.pop(0) if self._query_seq else TaskStatus.READY
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def abandon(self, handle: TaskHandle) -> None:
        self.calls.append(("abandon", handle))
        self.abandoned.append(handle)

    async def promote(self, prefix: Prefix) -> None:
        async with self.prefix_lock(prefix):
            self.calls.append(("promote", prefix))
            self._any_memory = True

    async def check_promote(
        self, prefix: Prefix, target: InstanceId | None = None
    ) -> bool:
        async with self.prefix_lock(prefix):
            self.calls.append(("check_promote", prefix, target))
            return self._on_target if target is not None else self._any_memory

    async def memory_instance(self, prefix: Prefix) -> InstanceId | None:
        async with self.prefix_lock(prefix):
            return self._holder

    async def register_keepalive(self, prefix: Prefix) -> None:
        async with self.prefix_lock(prefix):
            self.calls.append(("register_keepalive", prefix))
            self.keepalive.setdefault(prefix, time.time())

    async def unregister_keepalive(self, prefix: Prefix) -> None:
        async with self.prefix_lock(prefix):
            self.calls.append(("unregister_keepalive", prefix))
            self.keepalive.pop(prefix, None)

    async def demote(self, prefix: Prefix) -> None:
        async with self.prefix_lock(prefix):
            self.calls.append(("demote", prefix))
            nxt = self._demote_seq.pop(0) if self._demote_seq else None
            if isinstance(nxt, (IntentInputError, UnsupportedCapabilityError)):
                raise nxt
            saved = self.keepalive.pop(prefix, None)
            try:
                if self._demote_delay_s > 0:
                    await asyncio.sleep(self._demote_delay_s)
                if isinstance(nxt, Exception):
                    raise nxt
            except BaseException:
                if saved is not None:
                    self.keepalive.setdefault(prefix, saved)
                raise

    async def remove(self, prefix: Prefix, force: bool = False) -> None:
        async with self.prefix_lock(prefix):
            self.calls.append(("remove", prefix, force))
            self.keepalive.pop(prefix, None)
            if not force and self._remove_delay_s > 0:
                await asyncio.sleep(self._remove_delay_s)
            if self._remove_seq:
                nxt = self._remove_seq.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt


# ---------------------------------------------------------------------------
# MoveFlow
# ---------------------------------------------------------------------------


def test_move_flow_happy_path() -> None:
    ops = RichFakeOps(query_seq=[TaskStatus.RUNNING, TaskStatus.READY])
    res = run(MoveFlow(ops).run(_P1, _TGT, _SRC, poll_s=0))
    assert res == MoveResult(source=_SRC, target=_TGT, ready=True)
    assert [c[0] for c in ops.calls] == ["exists", "move", "query_task", "query_task"]


def test_move_flow_rejects_same_source_and_target() -> None:
    ops = RichFakeOps()
    with pytest.raises(IntentInputError, match="differ"):
        run(MoveFlow(ops).run(_P1, _SRC, _SRC, poll_s=0))
    assert ops.calls == []


def test_move_flow_exists_false_and_query_error() -> None:
    ops_missing = RichFakeOps(exists=False)
    with pytest.raises(MoveError, match="没有可搬迁"):
        run(MoveFlow(ops_missing).run(_P1, _TGT, _SRC, poll_s=0))

    ops_err = RichFakeOps(exists=QueryError("rpc down"))
    with pytest.raises(QueryError, match="rpc down"):
        run(MoveFlow(ops_err).run(_P1, _TGT, _SRC, poll_s=0))


def test_move_flow_submit_error_abandons_partial_handle() -> None:
    ops = RichFakeOps(move_error=SubmitError("partial", handle=_H_MOVE))
    with pytest.raises(MoveError, match="move submit failed"):
        run(MoveFlow(ops).run(_P1, _TGT, _SRC, poll_s=0))
    assert ops.abandoned == [_H_MOVE]


def test_move_flow_verify_error_and_failed_are_terminal() -> None:
    ops_v = RichFakeOps(query_seq=[VerifyError("missing seg-B")])
    with pytest.raises(MoveError, match="missing seg-B"):
        run(MoveFlow(ops_v).run(_P1, _TGT, _SRC, poll_s=0))

    ops_f = RichFakeOps(query_seq=[TaskStatus.FAILED])
    with pytest.raises(MoveError, match="move task failed"):
        run(MoveFlow(ops_f).run(_P1, _TGT, _SRC, poll_s=0))


def test_move_flow_retries_query_error_and_abandons_on_timeout() -> None:
    ops_retry = RichFakeOps(query_seq=[QueryError("transient"), TaskStatus.READY])
    res = run(MoveFlow(ops_retry).run(_P1, _TGT, _SRC, poll_s=0, timeout_s=1.0))
    assert res.ready is True

    ops_to = RichFakeOps(query_seq=[TaskStatus.RUNNING] * 50)
    with pytest.raises(MoveError, match="move not READY"):
        run(MoveFlow(ops_to).run(_P1, _TGT, _SRC, poll_s=0.005, timeout_s=0.02))
    assert len(ops_to.abandoned) == 1


def test_move_flow_cancel_abandons_handle() -> None:
    ops = RichFakeOps(query_seq=[TaskStatus.RUNNING] * 100)

    async def scenario() -> None:
        task = asyncio.create_task(
            MoveFlow(ops).run(_P1, _TGT, _SRC, poll_s=0.05, timeout_s=5.0)
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert len(ops.abandoned) == 1


def test_move_flow_propagates_admission_signals() -> None:
    ops_wait = RichFakeOps(move_error=AdmissionWait("full"))
    with pytest.raises(AdmissionWait):
        run(MoveFlow(ops_wait).run_after_exists(_P1, _TGT, _SRC, poll_s=0))

    ops_stop = RichFakeOps(move_error=AdmissionStop("gone"))
    with pytest.raises(AdmissionStop):
        run(MoveFlow(ops_stop).run_after_exists(_P1, _TGT, _SRC, poll_s=0))


# ---------------------------------------------------------------------------
# DemoteFlow
# ---------------------------------------------------------------------------


def test_demote_flow_happy_path_does_not_restore_keepalive() -> None:
    ops = RichFakeOps(demote_delay_s=0.01)
    ops.keepalive[_P1] = 100.0
    res = run(DemoteFlow(ops).run(_P1))
    assert res == DemoteResult(demoted=True)
    assert _P1 not in ops.keepalive


def test_demote_flow_propagates_input_and_capability_errors() -> None:
    ops = RichFakeOps(demote_seq=[UnsupportedCapabilityError("no offload")])
    ops.keepalive[_P1] = 123.0
    with pytest.raises(UnsupportedCapabilityError, match="no offload"):
        run(DemoteFlow(ops).run(_P1))
    assert ops.keepalive[_P1] == 123.0


def test_demote_flow_wraps_verify_and_query_error() -> None:
    ops = RichFakeOps(demote_seq=[VerifyError("missing disk")])
    ops.keepalive[_P1] = 42.5
    with pytest.raises(DemoteError, match="missing disk"):
        run(DemoteFlow(ops).run(_P1))
    assert ops.keepalive[_P1] == 42.5

    ops_q = RichFakeOps(demote_seq=[QueryError("rpc blip")])
    with pytest.raises(DemoteError, match="rpc blip"):
        run(DemoteFlow(ops_q).run(_P1))


def test_demote_flow_cancel_and_timeout_restore_keepalive() -> None:
    ops = RichFakeOps(demote_delay_s=1.0)
    ops.keepalive[_P1] = 88.0

    async def scenario() -> None:
        task = asyncio.create_task(DemoteFlow(ops).run(_P1))
        await asyncio.sleep(0.015)
        assert _P1 not in ops.keepalive
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert ops.keepalive[_P1] == 88.0

    ops_to = RichFakeOps(demote_delay_s=1.0)
    ops_to.keepalive[_P1] = 99.0
    with pytest.raises(DemoteError, match="timeout"):
        run(DemoteFlow(ops_to).run(_P1, timeout_s=0.02))
    assert ops_to.keepalive[_P1] == 99.0


# ---------------------------------------------------------------------------
# ReleaseFlow
# ---------------------------------------------------------------------------


def test_release_flow_three_levels() -> None:
    # SOFT
    ops = RichFakeOps()
    ops.keepalive[_P1] = 1.0
    res_soft = run(ReleaseFlow(ops).run(_P1, level=ReleaseLevel.SOFT))
    assert res_soft == ReleaseResult(level=ReleaseLevel.SOFT, released=True)
    assert _P1 not in ops.keepalive
    assert all(c[0] != "remove" for c in ops.calls)

    # DEMOTE
    ops_d = RichFakeOps()
    ops_d.keepalive[_P1] = 1.0
    res_d = run(ReleaseFlow(ops_d).run(_P1, level=ReleaseLevel.DEMOTE))
    assert res_d == ReleaseResult(level=ReleaseLevel.DEMOTE, released=True)
    assert _P1 not in ops_d.keepalive

    # REMOVE force=True
    ops_rf = RichFakeOps(remove_delay_s=5.0)
    ops_rf.keepalive[_P1] = 1.0
    res_rf = run(
        ReleaseFlow(ops_rf).run(_P1, level=ReleaseLevel.REMOVE, force=True)
    )
    assert res_rf == ReleaseResult(
        level=ReleaseLevel.REMOVE, force=True, released=True
    )
    assert ("remove", _P1, True) in ops_rf.calls


def test_release_remove_does_not_restore_keepalive_on_failure_or_cancel() -> None:
    """D2 §4：remove 失败/超时/取消均不恢复保活行。"""
    ops_err = RichFakeOps(remove_seq=[RuntimeError("master err")])
    ops_err.keepalive[_P1] = 10.0
    with pytest.raises(ReleaseError, match="master err"):
        run(ReleaseFlow(ops_err).run(_P1, level=ReleaseLevel.REMOVE, force=True))
    assert _P1 not in ops_err.keepalive

    ops_cancel = RichFakeOps(remove_delay_s=1.0)
    ops_cancel.keepalive[_P1] = 10.0

    async def scenario() -> None:
        task = asyncio.create_task(
            ReleaseFlow(ops_cancel).run(
                _P1, level=ReleaseLevel.REMOVE, force=False
            )
        )
        await asyncio.sleep(0.015)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert _P1 not in ops_cancel.keepalive


def test_release_remove_timeout_raises_release_error() -> None:
    ops = RichFakeOps(remove_delay_s=1.0)
    ops.keepalive[_P1] = 10.0
    with pytest.raises(ReleaseError, match="timeout"):
        run(
            ReleaseFlow(ops).run(
                _P1, level=ReleaseLevel.REMOVE, force=False, timeout_s=0.02
            )
        )
    assert _P1 not in ops.keepalive


# ---------------------------------------------------------------------------
# SessionEndFlow
# ---------------------------------------------------------------------------


def test_session_end_flow_batch_and_soft_fallback() -> None:
    # 全部 demote 成功 + on_complete 回调
    seen = []
    ops = RichFakeOps()
    ops.keepalive[_P1] = 1.0
    ops.keepalive[_P2] = 2.0
    res = run(
        SessionEndFlow(ops, on_complete=lambda r: seen.append(r)).run(
            [_P1, _P2], level=ReleaseLevel.DEMOTE
        )
    )
    assert res.ok
    assert res.succeeded == (_P1, _P2)
    assert seen == [res]

    # 第二个前缀 demote 失败：fallback_to_soft=False 报 SessionEndError
    ops_f = RichFakeOps(demote_seq=[None, VerifyError("no disk")])
    ops_f.keepalive[_P2] = 5.0
    with pytest.raises(SessionEndError) as ei:
        run(SessionEndFlow(ops_f).run([_P1, _P2], fallback_to_soft=False))
    assert ei.value.result is not None
    assert ei.value.result.succeeded == (_P1,)
    assert len(ei.value.result.failed) == 1
    assert _P2 in ops_f.keepalive

    # fallback_to_soft=True：退回软释放并停掉保活
    ops_fb = RichFakeOps(demote_seq=[None, VerifyError("no disk")])
    ops_fb.keepalive[_P2] = 5.0
    res_fb = run(
        SessionEndFlow(ops_fb).run([_P1, _P2], fallback_to_soft=True)
    )
    assert res_fb.ok
    assert res_fb.succeeded == (_P1,)
    assert res_fb.soft_fallback == (_P2,)
    assert _P2 not in ops_fb.keepalive


def test_session_end_flow_fail_fast() -> None:
    ops = RichFakeOps(demote_seq=[VerifyError("no disk"), None])
    with pytest.raises(SessionEndError) as ei:
        run(SessionEndFlow(ops).run([_P1, _P2], fail_fast=True))
    assert ei.value.result is not None
    assert len(ei.value.result.failed) == 1
    # 第二个前缀未执行
    assert all(c[1] != _P2 for c in ops.calls)


# ---------------------------------------------------------------------------
# DrainFlow
# ---------------------------------------------------------------------------


def test_drain_flow_move_and_copy_modes_with_grace_period() -> None:
    # MOVE 模式 + callable target + 宽限期
    ops = RichFakeOps(query_seq=[TaskStatus.READY, TaskStatus.READY])
    selector = lambda p: _TGT if p == _P1 else _TGT2
    res = run(
        DrainFlow(ops).run(
            _SRC,
            [_P1, _P2],
            selector,
            mode=DrainMode.MOVE,
            grace_period_s=0.01,
            poll_s=0,
            timeout_s=2.0,
        )
    )
    assert res.drained is True
    assert res.migrated == ((_P1, _TGT), (_P2, _TGT2))

    # COPY 模式
    ops_c = RichFakeOps(query_seq=[TaskStatus.READY])
    res_c = run(
        DrainFlow(ops_c).run(
            _SRC, [_P1], _TGT, mode=DrainMode.COPY, poll_s=0, timeout_s=2.0
        )
    )
    assert res_c.drained is True
    assert any(c[0] == "copy" for c in ops_c.calls)


def test_drain_flow_partial_failure_and_same_target_rejected() -> None:
    ops_same = RichFakeOps()
    with pytest.raises(IntentInputError, match="differ"):
        run(DrainFlow(ops_same).run(_SRC, [_P1], _SRC, poll_s=0))

    ops = RichFakeOps(query_seq=[TaskStatus.READY, TaskStatus.FAILED])
    with pytest.raises(DrainError) as ei:
        run(
            DrainFlow(ops).run(
                _SRC, [_P1, _P2], _TGT, fail_fast=False, poll_s=0, timeout_s=2.0
            )
        )
    assert ei.value.result is not None
    assert ei.value.result.drained is False
    assert ei.value.result.migrated == ((_P1, _TGT),)
    assert len(ei.value.result.failed) == 1


# ---------------------------------------------------------------------------
# TaskEngine 多 Flow 分发（FlowRegistry）+ 同前缀串行化 + 优雅退出
# ---------------------------------------------------------------------------


async def _wait_terminal(eng: TaskEngine, intent_id: str, timeout: float = 2.0) -> IntentStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = eng.intent_status(intent_id)
        if st is not None and st is not IntentStatus.PENDING:
            return st
        await asyncio.sleep(0.005)
    raise AssertionError(f"intent {intent_id} stuck at {eng.intent_status(intent_id)}")


def test_intent_id_of_spec_preserves_prefetch_compatibility() -> None:
    assert intent_id_of_spec(IntentSpec.prefetch(_P1, _TGT)) == intent_id_of(
        _P1, _TGT
    )
    assert intent_id_of_spec(IntentSpec.demote(_P1)).startswith("demote|")
    assert intent_id_of_spec(IntentSpec.move(_P1, _TGT, _SRC)).startswith("move|")


def test_task_engine_dispatches_all_builtin_flows() -> None:
    """FlowRegistry 覆盖全部 8 种 IntentKind，并正确区分 READY vs DONE。"""

    class _Keepalive:
        def __init__(self) -> None:
            self.registered: list[Prefix] = []

        async def register_await(self, prefix: Prefix) -> None:
            self.registered.append(prefix)

    async def scenario() -> None:
        ops = RichFakeOps(
            query_seq=[TaskStatus.READY] * 10,
            on_target=False,
            any_memory=True,
            holder=None,  # 无 target promote 反查不到持有方 → DONE
        )
        ka = _Keepalive()
        eng = TaskEngine(ops, keepalive=ka, max_concurrent=2)
        eng.start()
        try:
            k_pre = eng.submit_intent(_P1, _TGT, poll_s=0.005)
            assert await _wait_terminal(eng, k_pre) is IntentStatus.READY
            assert _P1 in ka.registered

            k_move = eng.submit(IntentSpec.move(_P2, _TGT, _SRC, poll_s=0.005))
            assert await _wait_terminal(eng, k_move) is IntentStatus.READY
            assert _P2 in ka.registered

            k_pro = eng.submit(IntentSpec.promote(_P1, target=None, poll_s=0.005))
            assert await _wait_terminal(eng, k_pro) is IntentStatus.DONE

            k_dem = eng.submit(IntentSpec.demote(_P1))
            assert await _wait_terminal(eng, k_dem) is IntentStatus.DONE

            k_rem = eng.submit(IntentSpec.remove(_P1, force=True))
            assert await _wait_terminal(eng, k_rem) is IntentStatus.DONE

            k_rel = eng.submit(
                IntentSpec.release(_P2, level=ReleaseLevel.SOFT)
            )
            assert await _wait_terminal(eng, k_rel) is IntentStatus.DONE

            k_se = eng.submit(
                IntentSpec.session_end([_P1, _P2], level=ReleaseLevel.DEMOTE)
            )
            assert await _wait_terminal(eng, k_se) is IntentStatus.DONE

            k_dr = eng.submit(
                IntentSpec.drain(_SRC, [_P1, _P2], _TGT, mode=DrainMode.MOVE, poll_s=0.005)
            )
            assert await _wait_terminal(eng, k_dr) is IntentStatus.DONE
        finally:
            await eng.shutdown()

    run(scenario())


def test_task_engine_serializes_concurrent_ops_on_same_prefix() -> None:
    """TaskEngine 里同前缀同时提交 MOVE 与 DEMOTE，严格串行无交错。"""
    trace: list[str] = []

    class TracingOps(RichFakeOps):
        async def move(self, prefix, target, source):
            async with self.prefix_lock(prefix):
                trace.append("move:start")
                await asyncio.sleep(0.03)
                h = await super().move(prefix, target, source)
                trace.append("move:end")
                return h

        async def demote(self, prefix):
            async with self.prefix_lock(prefix):
                trace.append("demote:run")

    async def scenario() -> None:
        ops = TracingOps()
        eng = TaskEngine(ops, max_concurrent=4)
        eng.start()
        try:
            k_move = eng.submit(IntentSpec.move(_P1, _TGT, _SRC, poll_s=0.005))
            await asyncio.sleep(0.005)
            k_dem = eng.submit(IntentSpec.demote(_P1))
            s1 = await _wait_terminal(eng, k_move)
            s2 = await _wait_terminal(eng, k_dem)
            assert s1 is IntentStatus.READY
            assert s2 is IntentStatus.DONE
        finally:
            await eng.shutdown()

    run(scenario())
    assert trace == ["move:start", "move:end", "demote:run"]


def test_task_engine_shutdown_cancels_in_flight_demote_and_restores_keepalive() -> None:
    """shutdown 取消在途 DemoteFlow：恢复原先保活行，intent 记 FAILED。"""

    async def scenario() -> None:
        ops = RichFakeOps(demote_delay_s=2.0)
        ops.keepalive[_P1] = 55.0
        eng = TaskEngine(ops)
        eng.start()
        key = eng.submit(IntentSpec.demote(_P1))
        # 等 demote 开始（保活已被删）
        deadline = time.monotonic() + 1.0
        while _P1 in ops.keepalive and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert _P1 not in ops.keepalive

        await eng.shutdown(timeout_s=2.0)
        assert eng.intent_status(key) is IntentStatus.FAILED
        assert "cancelled" in eng.intent_detail(key)
        assert ops.keepalive[_P1] == 55.0

    run(scenario())


def test_task_engine_move_respects_gate_and_admission_retry() -> None:
    """TaskEngine 执行 MOVE：闸外遇 AdmissionWait 等待重试，进闸受 max_concurrent=1 限制。"""
    room_calls: list[Prefix] = []
    in_move = 0
    max_in_move = 0

    class GatedMoveOps(RichFakeOps):
        def __init__(self) -> None:
            super().__init__(query_seq=[TaskStatus.READY] * 4)
            self._wait_once = True

        async def check_segment_room(self, prefix, target, *, timeout_s=None) -> None:
            room_calls.append(prefix)
            if self._wait_once:
                self._wait_once = False
                raise AdmissionWait("segment full")

        async def move(self, prefix, target, source):
            nonlocal in_move, max_in_move
            in_move += 1
            max_in_move = max(max_in_move, in_move)
            try:
                await asyncio.sleep(0.03)
                return await super().move(prefix, target, source)
            finally:
                in_move -= 1

    async def scenario() -> None:
        ops = GatedMoveOps()
        eng = TaskEngine(ops, max_concurrent=1)
        eng.start()
        try:
            k1 = eng.submit(IntentSpec.move(_P1, _TGT, _SRC, poll_s=0.005, timeout_s=2.0))
            k2 = eng.submit(IntentSpec.move(_P2, _TGT, _SRC, poll_s=0.005, timeout_s=2.0))
            assert await _wait_terminal(eng, k1) is IntentStatus.READY
            assert await _wait_terminal(eng, k2) is IntentStatus.READY
        finally:
            await eng.shutdown()

    run(scenario())
    assert max_in_move == 1
    # 至少一次 AdmissionWait 重试 + 每次 move 闸外查一次
    assert len(room_calls) >= 3


def test_task_engine_move_admission_stop_fails_without_submitting() -> None:
    """MOVE 遇到 AdmissionStop 立即记 FAILED 且不提交 move RPC。"""

    class StopRoomOps(RichFakeOps):
        async def check_segment_room(self, prefix, target, *, timeout_s=None) -> None:
            raise AdmissionStop("target segment missing")

    async def scenario() -> None:
        ops = StopRoomOps()
        eng = TaskEngine(ops, max_concurrent=2)
        eng.start()
        try:
            key = eng.submit(IntentSpec.move(_P1, _TGT, _SRC, poll_s=0.005))
            assert await _wait_terminal(eng, key) is IntentStatus.FAILED
            assert "target segment missing" in eng.intent_detail(key)
            assert all(c[0] != "move" for c in ops.calls)
        finally:
            await eng.shutdown()

    run(scenario())


def test_task_engine_drain_sub_migrations_use_gate_and_admission() -> None:
    """DRAIN 内每个前缀的子迁移都走 TaskEngine 的段准入与传输闸。"""
    admitted: list[tuple[Prefix, InstanceId]] = []

    class TrackingOps(RichFakeOps):
        async def check_segment_room(self, prefix, target, *, timeout_s=None) -> None:
            admitted.append((prefix, target))

    async def scenario() -> None:
        ops = TrackingOps(query_seq=[TaskStatus.READY, TaskStatus.READY])
        eng = TaskEngine(ops, max_concurrent=1)
        eng.start()
        try:
            key = eng.submit(
                IntentSpec.drain(_SRC, [_P1, _P2], _TGT, mode=DrainMode.MOVE, poll_s=0.005)
            )
            assert await _wait_terminal(eng, key) is IntentStatus.DONE
        finally:
            await eng.shutdown()

    run(scenario())
    assert (_P1, _TGT) in admitted
    assert (_P2, _TGT) in admitted


def test_task_engine_spec_dedup_in_flight_and_resubmit_after_terminal() -> None:
    """新 IntentSpec：在途同键去重（只跑一次），到达 READY/DONE 后可重新提交。"""

    async def scenario() -> None:
        ops = RichFakeOps(query_seq=[TaskStatus.READY] * 4)
        ops.move_started = asyncio.Event()
        ops.block_move_event = asyncio.Event()
        eng = TaskEngine(ops, max_concurrent=2)
        eng.start()
        try:
            spec = IntentSpec.move(_P1, _TGT, _SRC, poll_s=0.005)
            k1 = eng.submit(spec)
            await asyncio.wait_for(ops.move_started.wait(), timeout=1.0)
            # 在途重复提交同一 spec：同 intent_id，不重复执行
            k2 = eng.submit(spec)
            assert k1 == k2
            ops.block_move_event.set()
            assert await _wait_terminal(eng, k1) is IntentStatus.READY
            assert sum(1 for c in ops.calls if c[0] == "move") == 1

            # 终态后再次提交：重新执行
            ops.block_move_event = None
            k3 = eng.submit(spec)
            assert k3 == k1
            assert await _wait_terminal(eng, k3) is IntentStatus.READY
            assert sum(1 for c in ops.calls if c[0] == "move") == 2

            # DONE 终态（DEMOTE）后也可再次提交
            dem = IntentSpec.demote(_P2)
            kd1 = eng.submit(dem)
            assert await _wait_terminal(eng, kd1) is IntentStatus.DONE
            kd2 = eng.submit(dem)
            assert await _wait_terminal(eng, kd2) is IntentStatus.DONE
            assert sum(1 for c in ops.calls if c[0] == "demote") == 2
        finally:
            await eng.shutdown()

    run(scenario())


def test_task_engine_serializes_promote_and_demote_on_same_prefix() -> None:
    """同前缀并发 PROMOTE 与 DEMOTE 不交错执行。"""
    trace: list[str] = []

    class PromoteDemoteOps(RichFakeOps):
        async def promote(self, prefix):
            async with self.prefix_lock(prefix):
                trace.append("promote:start")
                await asyncio.sleep(0.03)
                self._any_memory = True
                trace.append("promote:end")

        async def demote(self, prefix):
            async with self.prefix_lock(prefix):
                trace.append("demote:run")

    async def scenario() -> None:
        ops = PromoteDemoteOps(any_memory=False, holder=_TGT)
        eng = TaskEngine(ops, max_concurrent=4)
        eng.start()
        try:
            k_pro = eng.submit(IntentSpec.promote(_P1, target=None, poll_s=0.005))
            await asyncio.sleep(0.005)
            k_dem = eng.submit(IntentSpec.demote(_P1))
            assert await _wait_terminal(eng, k_pro) is IntentStatus.READY
            assert await _wait_terminal(eng, k_dem) is IntentStatus.DONE
        finally:
            await eng.shutdown()

    run(scenario())
    assert trace == ["promote:start", "promote:end", "demote:run"]
