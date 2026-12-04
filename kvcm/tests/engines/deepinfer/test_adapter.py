"""DeepInfer Phase 1C 读写薄适配层与 Host Staging 集成测试（无 torch/NPU 纯 CPU 可跑）。

覆盖范围：
1. Host Staging 与原生字节布局：block paged gather/scatter、SWA StateBlock/ring
   重排（extra_state 开/关、32B 层对齐、dropped 区保护、与参考公式逐字节一致）、
   有界缓冲池复用/耗尽/超时 quarantine/停机 drain、bytearray/MockDeviceTensor/numpy 兼容。
2. 写侧钩子边界：`pe_prepare_save_kvcache` / `pe_do_save_kvcache` / `copy_decode_states` /
   `do_save_kvcache`，含分块 prefill 中间块不写 SWA、末块按 `C = ((L - 1) // 128) * 128`
   落盘、127/128/129 边界、decode 结束使用 `copy_state` 副本对齐锚点。
3. 读侧钩子边界：`add_request(enqueue=False)` / `Scheduler.try_allocate_seq` /
   `add_sequence`，覆盖冷写、跨用户热命中、block 命中/SWA miss 有界重放且严格不覆写
   已命中 block KV、SWA 单独命中不复用、异常降级（probe/read/timeout/evict race/
   alloc 失败/写失败）与多 shard / layout-id / model-revision / scope 隔离。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import pytest

from kvcm.engines.deepinfer.adapter import (
    DEEPINFER_68F0EDBE_ANCHORS,
    AdapterConfig,
    DeepInferKeyBuilder,
    DeepInferKvAdapter,
    RecoveryMode,
    attach_to_llm_engine,
    compute_decode_swa_checkpoint,
    compute_max_hit_tokens,
    compute_prefill_swa_checkpoint,
    mask_prompt_metadata_for_replay,
    mask_replay_slot_mapping,
)
from kvcm.engines.deepinfer.staging import (
    LOGICAL_TOKENS_PER_PAGE,
    BlockPageLayout,
    HostStagingPool,
    MockDeviceTensor,
    StagingPoolExhaustedError,
    SwaStateLayout,
    deserialize_swa_state_from_staging,
    gather_block_page_to_staging,
    scatter_block_page_from_staging,
    serialize_swa_state_to_staging,
)
from kvcm.engines.deepinfer.store import StorageBackend

pytestmark = pytest.mark.smoke


# ---------------------------------------------------------------------------
# Fake StorageBackend & Fake DeepInfer Engine（对齐 3rdparty/deepinfer@68f0edbe）
# ---------------------------------------------------------------------------


class FakeStorageBackend(StorageBackend):
    """内存对象池：严格遵守 `StorageBackend` 字节契约，支持精准故障注入。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.objects: dict[str, bytes] = {}
        self.exists_calls: list[str] = []
        self.get_calls: list[str] = []
        self.put_calls: list[str] = []

        self.fail_exists_exc: Exception | None = None
        self.fail_get_exc: Exception | None = None
        self.fail_put_exc: Exception | None = None
        self.fail_get_keys: dict[str, Exception] = {}
        self.fail_put_keys: dict[str, Exception] = {}
        self.evict_on_get_keys: set[str] = set()

    def put(self, key: str, source: memoryview) -> None:
        self.put_calls.append(key)
        if key in self.fail_put_keys:
            raise self.fail_put_keys[key]
        if self.fail_put_exc is not None:
            raise self.fail_put_exc
        self.objects[key] = bytes(source)

    def get_into(self, key: str, target: memoryview) -> bool:
        self.get_calls.append(key)
        if key in self.fail_get_keys:
            raise self.fail_get_keys[key]
        if self.fail_get_exc is not None:
            raise self.fail_get_exc
        if key in self.evict_on_get_keys:
            self.evict_on_get_keys.remove(key)
            self.objects.pop(key, None)
            return False
        payload = self.objects.get(key)
        if payload is None:
            return False
        if len(payload) != len(target):
            raise ValueError(
                f"{self.name}: size mismatch for {key}: stored={len(payload)}, target={len(target)}"
            )
        target[:] = payload
        return True

    def exists(self, key: str) -> bool:
        self.exists_calls.append(key)
        if self.fail_exists_exc is not None:
            raise self.fail_exists_exc
        return key in self.objects

    def clear(self) -> None:
        self.objects.clear()


class FakeSyncEvent:
    def __init__(self) -> None:
        self.record_count = 0
        self.sync_count = 0

    def record(self, stream: Any = None) -> None:
        self.record_count += 1

    def synchronize(self) -> None:
        self.sync_count += 1


class FakeSequenceStatus(Enum):
    WAITING = 0
    RUNNING = 1
    FINISHED_STOPPED = 3
    FINISHED_LENGTH_CAPPED = 4
    FINISHED_ABORTED = 5


class FakeSequenceData:
    def __init__(self, prompt_token_ids: list[int]) -> None:
        self.token_ids = [int(t) for t in prompt_token_ids]
        self.prompt_len = len(self.token_ids)

    def get_token_ids(self) -> list[int]:
        return list(self.token_ids)

    def get_len(self) -> int:
        return len(self.token_ids)

    def append_token_id(self, token_id: int) -> None:
        self.token_ids.append(int(token_id))


@dataclass
class FakeSequence:
    """镜像 `3rdparty/deepinfer/csrc/engine/sequence.hpp` 与 `pybind_sequence.cpp`。"""

    seq_id: int
    request_id: str
    user_id: str
    data: FakeSequenceData
    block_size: int = LOGICAL_TOKENS_PER_PAGE
    status: FakeSequenceStatus = FakeSequenceStatus.WAITING
    schedulable: bool = True
    cached_hit_tokens: int = 0
    num_cached_tokens: int = 0
    swa_valid_start: int = 0
    block_table: list[int] = field(default_factory=list)
    state_id: int = -1
    last_copy_state_token_idx: int = 0
    chunked_rest_len: int = 0
    total_inflight_tokens: int = 0
    chunk_checkpoints: list[int] = field(default_factory=list)

    def get_len(self) -> int:
        return self.data.get_len()

    def get_prompt_len(self) -> int:
        return self.data.prompt_len

    def get_num_blocks(self) -> int:
        base = max(self.get_len(), self.num_cached_tokens + 1 + self.total_inflight_tokens)
        return (base + self.block_size - 1) // self.block_size

    def is_finished(self) -> bool:
        return self.status.value >= FakeSequenceStatus.FINISHED_STOPPED.value


@dataclass
class FakeSchedulerOutputs:
    scheduled_seqs: list[FakeSequence]
    finished_seqs: list[FakeSequence]
    prompt_run: bool


class FakeBlockManager:
    """镜像 `csrc/engine/block_manager.hpp`（0 号块保留，有效物理块 [1, num_blocks)）。"""

    def __init__(self, num_blocks: int) -> None:
        self.num_blocks = num_blocks
        self._free = list(range(num_blocks - 1, 0, -1))

    def can_allocate(self, count: int) -> bool:
        return len(self._free) >= count

    def allocate(self, count: int) -> list[int]:
        if count > len(self._free):
            raise RuntimeError("insufficient free blocks")
        return [self._free.pop() for _ in range(count)]

    def free(self, block_ids: list[int]) -> None:
        for b in block_ids:
            if b > 0:
                self._free.append(b)


class FakeScheduler:
    """镜像 `csrc/engine/scheduler.hpp` 的 `try_allocate_seq` / `add_sequence` / `free_seq`。"""

    def __init__(self, num_blocks: int = 128, num_states: int = 32) -> None:
        self.block_manager = FakeBlockManager(num_blocks)
        self.state_manager = FakeBlockManager(num_states)
        self.waiting: list[FakeSequence] = []
        self.running: list[FakeSequence] = []
        self.fail_try_allocate = False
        self.try_allocate_calls: list[str] = []

    def try_allocate_seq(self, seq: FakeSequence) -> bool:
        self.try_allocate_calls.append(seq.request_id)
        assert seq.status == FakeSequenceStatus.WAITING
        assert not seq.block_table
        assert seq.state_id == -1
        if self.fail_try_allocate:
            return False
        need = seq.get_num_blocks()
        if not self.block_manager.can_allocate(need) or not self.state_manager.can_allocate(1):
            return False
        seq.block_table = self.block_manager.allocate(need)
        seq.state_id = self.state_manager.allocate(1)[0]
        return True

    def add_sequence(self, seq: FakeSequence) -> None:
        self.waiting.append(seq)

    def ensure_allocated(self, seq: FakeSequence) -> None:
        if not seq.block_table:
            assert self.try_allocate_seq(seq)
        need = seq.get_num_blocks()
        if len(seq.block_table) < need:
            seq.block_table.extend(self.block_manager.allocate(need - len(seq.block_table)))

    def free_seq(self, seq: FakeSequence) -> None:
        if seq.state_id != -1:
            self.state_manager.free([seq.state_id])
            seq.state_id = -1
        if seq.block_table:
            self.block_manager.free(seq.block_table)
            seq.block_table.clear()


def _deterministic_token_bytes(
    *,
    tag: str,
    shard: str,
    layer_idx: int,
    token_pos: int,
    token_id: int,
    nbytes: int,
) -> bytes:
    """按 (tag, shard, layer, pos, token_id) 生成确定性字节，便于字节级等价与防覆写验证。"""
    seed = f"{tag}:{shard}:{layer_idx}:{token_pos}:{token_id}".encode("utf-8")
    out = bytearray()
    counter = 0
    while len(out) < nbytes:
        out.extend(hashlib.blake2b(seed + counter.to_bytes(2, "little"), digest_size=32).digest())
        counter += 1
    return bytes(out[:nbytes])


class _FakeCacheEngine:
    def __init__(self, gpu_blocks: Any, gpu_states: Any) -> None:
        self.gpu_blocks = gpu_blocks
        self.gpu_states = gpu_states


class _FakeDriverWorker:
    def __init__(self, cache_engine: _FakeCacheEngine) -> None:
        self.cache_engine = cache_engine


class FakeDeepInferEngine:
    """高保真模拟 `LLMEngine`（`3rdparty/deepinfer@68f0edbe`）生命周期与前向写入。

    - 支持单 shard 与多 shard（`dict[str, MockDeviceTensor]`）；
    - 在 prefill 前向中构建与 `prepare_prompt_v4` 同构的 `positions_c` /
      `slot_mapping_store_ca` / `cu_compressed_seqlens_q`，并在写入前调用
      `adapter.apply_replay_write_mask`；若某槽位未被置 `-1`，则写入物理 block，
      若被置 `-1`（官方 sentinel），则严格跳过不写；
    - 严格按照 `llm_engine.py:865-868, 955-956, 1008-1011` 的顺序调用四个保存 hook。
    """

    def __init__(
        self,
        block_layout: BlockPageLayout,
        swa_layout: SwaStateLayout,
        *,
        num_blocks: int = 128,
        num_states: int = 32,
        enable_copy_state: bool = True,
        compress_ratio: int = 2,
    ) -> None:
        self.block_layout = block_layout
        self.swa_layout = swa_layout
        self.compress_ratio = compress_ratio
        self.scheduler = FakeScheduler(num_blocks=num_blocks, num_states=num_states)
        self._seq_counter = 0

        if len(block_layout.shards) == 1:
            self._blocks_by_shard = {
                block_layout.shards[0]: MockDeviceTensor(num_blocks, block_layout.bytes_per_block)
            }
            gpu_blocks: Any = self._blocks_by_shard[block_layout.shards[0]]
        else:
            self._blocks_by_shard = {
                s: MockDeviceTensor(num_blocks, block_layout.bytes_per_block, device=f"mock:npu:{i}")
                for i, s in enumerate(block_layout.shards)
            }
            gpu_blocks = self._blocks_by_shard

        state_row_bytes = max(swa_layout.total_bytes_kvstore, 32)
        if len(swa_layout.shards) == 1:
            self._states_by_shard = {
                swa_layout.shards[0]: MockDeviceTensor(num_states, state_row_bytes, fill_byte=0xAA)
            }
            gpu_states: Any = self._states_by_shard[swa_layout.shards[0]]
            copy_state: Any = (
                MockDeviceTensor(num_states, state_row_bytes) if enable_copy_state else None
            )
            self._copy_states_by_shard = (
                {swa_layout.shards[0]: copy_state} if enable_copy_state else None
            )
        else:
            self._states_by_shard = {
                s: MockDeviceTensor(num_states, state_row_bytes, device=f"mock:npu:{i}", fill_byte=0xAA)
                for i, s in enumerate(swa_layout.shards)
            }
            gpu_states = self._states_by_shard
            if enable_copy_state:
                self._copy_states_by_shard = {
                    s: MockDeviceTensor(num_states, state_row_bytes, device=f"mock:npu:{i}")
                    for i, s in enumerate(swa_layout.shards)
                }
                copy_state = self._copy_states_by_shard
            else:
                self._copy_states_by_shard = None
                copy_state = None

        self.driver_worker = _FakeDriverWorker(_FakeCacheEngine(gpu_blocks, gpu_states))
        self.copy_state = copy_state
        self.copy_state_event = FakeSyncEvent() if enable_copy_state else None

        # 记录前向实际触发过的物理块写入集合，供测试断言“已命中 block 绝未被覆写”
        self.forward_written_physical_blocks: list[int] = []
        self.forward_masked_slots_history: list[int] = []

    # 虚函数钩子（默认空操作，与 llm_engine.py:840-851 一致）
    def copy_decode_states(self, scheduler_outputs: FakeSchedulerOutputs) -> bool:
        return False

    def do_save_kvcache(self, scheduled: list[FakeSequence], finished: list[FakeSequence]) -> None:
        return None

    def pe_prepare_save_kvcache(
        self, scheduled: list[FakeSequence], finished: list[FakeSequence]
    ) -> None:
        return None

    def pe_do_save_kvcache(
        self, scheduled: list[FakeSequence], finished: list[FakeSequence]
    ) -> None:
        return None

    def do_copy_state(self, seqs: list[FakeSequence]) -> None:
        """镜像 `llm_engine.py:816-827` `LLMEngine.do_copy_state`。"""
        if self._copy_states_by_shard is None:
            return
        for seq in seqs:
            if seq.state_id != -1:
                for shard, dst_tbl in self._copy_states_by_shard.items():
                    src_tbl = self._states_by_shard[shard]
                    dst_tbl.set_row_bytes(seq.state_id, src_tbl.row_bytes(seq.state_id))
                seq.last_copy_state_token_idx = seq.num_cached_tokens

    def add_request(
        self,
        *,
        user_id: str,
        request_id: str,
        sampling_params: Any,
        prompt_token_ids: list[int],
        multi_modal_data: dict[str, Any] | None = None,
        arrival_time: float | None = None,
        extra: dict[str, Any] | None = None,
        enqueue: bool = True,
        chunk_checkpoints: list[int] | None = None,
    ) -> FakeSequence:
        self._seq_counter += 1
        seq = FakeSequence(
            seq_id=self._seq_counter,
            request_id=request_id,
            user_id=user_id,
            data=FakeSequenceData(list(prompt_token_ids)),
            chunk_checkpoints=list(chunk_checkpoints or []),
        )
        if enqueue:
            self.scheduler.add_sequence(seq)
        return seq

    def run_prefill(
        self,
        seq: FakeSequence,
        adapter: DeepInferKvAdapter | None = None,
        *,
        max_chunk_tokens: int | None = None,
        write_tag: str = "cold",
        use_attached_hooks: bool = False,
    ) -> list[dict[str, Any]]:
        """模拟 prefill（含分块），返回每个 chunk 的执行轨迹。"""
        self.scheduler.ensure_allocated(seq)
        prompt_len = seq.get_prompt_len()
        tokens = seq.data.get_token_ids()
        traces: list[dict[str, Any]] = []

        while seq.num_cached_tokens < prompt_len:
            q_start = seq.num_cached_tokens
            remaining = prompt_len - q_start
            seqlen_q = remaining if max_chunk_tokens is None else min(remaining, max_chunk_tokens)
            seqlen_k = q_start + seqlen_q
            is_last_chunk = seqlen_k >= prompt_len

            seq.total_inflight_tokens = seqlen_q
            seq.chunked_rest_len = 0 if is_last_chunk else (prompt_len - seqlen_k)
            if is_last_chunk:
                seq.status = FakeSequenceStatus.RUNNING

            # 构建与 prepare_tensor_input_v4.cpp:53-75 同构的压缩写槽元数据
            ratio = self.compress_ratio
            cbs = LOGICAL_TOKENS_PER_PAGE // ratio
            positions_c: list[int] = []
            slot_ca: list[int] = []
            for j in range(q_start // ratio, seqlen_k // ratio):
                positions_c.append(j * ratio)
                slot_ca.append(seq.block_table[j // cbs] * cbs + (j % cbs))
            if not positions_c:
                positions_c.append(0)
                slot_ca.append(-1)

            prompt_inputs = {
                "positions_c": {str(ratio): positions_c},
                "slot_mapping_store_ca": {str(ratio): slot_ca},
                "cu_compressed_seqlens_q": {str(ratio): [0, len(positions_c)]},
            }

            masked_count = 0
            if adapter is not None:
                masked_count = adapter.apply_replay_write_mask(prompt_inputs, [seq])
            self.forward_masked_slots_history.append(masked_count)

            # 1. 前向写入 block KV：严格尊重 slot == -1 不写（store_kv_cache.py:48）
            touched_blocks = self._simulate_block_forward_writes(
                seq=seq,
                tokens=tokens,
                positions_c=positions_c,
                slot_ca=slot_ca,
                ratio=ratio,
                cbs=cbs,
                write_tag=write_tag,
            )
            self.forward_written_physical_blocks.extend(sorted(touched_blocks))

            # 2. 前向写入 SWA ring（[q_start, seqlen_k) 写入 stored SWA，dropped 区放哨兵）
            self._simulate_swa_forward_writes(
                seq=seq,
                tokens=tokens,
                start_pos=q_start,
                end_pos=seqlen_k,
                write_tag=write_tag,
            )

            # 3. pre_sampler_sync -> pe_prepare_save_kvcache (llm_engine.py:868)
            prepare_plans = None
            write_summary = None
            if use_attached_hooks:
                self.pe_prepare_save_kvcache([seq], [])
                # 4. post_process -> pe_do_save_kvcache (llm_engine.py:1008)
                self.pe_do_save_kvcache([seq], [])
            elif adapter is not None:
                prepare_plans = adapter.pe_prepare_save_kvcache([seq], [])
                write_summary = adapter.pe_do_save_kvcache(
                    [seq],
                    [],
                    gpu_blocks=self.driver_worker.cache_engine.gpu_blocks,
                    gpu_states=self.driver_worker.cache_engine.gpu_states,
                )

            # 5. _process_model_outputs 推进 num_cached_tokens 并清 inflight (scheduler.hpp:1020)
            seq.num_cached_tokens = seqlen_k
            seq.total_inflight_tokens = 0
            traces.append(
                {
                    "q_start": q_start,
                    "seqlen_q": seqlen_q,
                    "seqlen_k": seqlen_k,
                    "is_last_chunk": is_last_chunk,
                    "masked_slots": masked_count,
                    "touched_physical_blocks": sorted(touched_blocks),
                    "prepare_plans": prepare_plans,
                    "write_summary": write_summary,
                }
            )
        return traces

    def run_decode_step(
        self,
        seq: FakeSequence,
        new_token_ids: list[int],
        adapter: DeepInferKvAdapter | None = None,
        *,
        finish: bool = False,
        mutate_live_swa_after_copy: bool = False,
        use_attached_hooks: bool = False,
    ) -> Any:
        """模拟单个 decode step（含 128-token 跨界 copy_state 与请求结束落盘）。"""
        start_pos = seq.num_cached_tokens
        for tok in new_token_ids:
            seq.data.append_token_id(tok)
        self.scheduler.ensure_allocated(seq)
        end_pos = start_pos + len(new_token_ids)
        tokens = seq.data.get_token_ids()

        # 写入新产生的 block KV 槽位与 SWA ring 槽位
        ratio = self.compress_ratio
        cbs = LOGICAL_TOKENS_PER_PAGE // ratio
        positions_c: list[int] = []
        slot_ca: list[int] = []
        for j in range(start_pos // ratio, end_pos // ratio):
            positions_c.append(j * ratio)
            slot_ca.append(seq.block_table[j // cbs] * cbs + (j % cbs))
        self._simulate_block_forward_writes(
            seq=seq,
            tokens=tokens,
            positions_c=positions_c,
            slot_ca=slot_ca,
            ratio=ratio,
            cbs=cbs,
            write_tag="decode",
        )
        self._simulate_swa_forward_writes(
            seq=seq,
            tokens=tokens,
            start_pos=start_pos,
            end_pos=end_pos,
            write_tag="decode",
        )
        seq.num_cached_tokens = end_pos

        sched_out = FakeSchedulerOutputs(
            scheduled_seqs=[seq],
            finished_seqs=[seq] if finish else [],
            prompt_run=False,
        )
        if finish:
            seq.status = FakeSequenceStatus.FINISHED_STOPPED

        # llm_engine.py:955-956: copy_decode_states + copy_state_event.record()
        copied = False
        if use_attached_hooks:
            copied = self.copy_decode_states(sched_out)
        elif adapter is not None:
            copied = adapter.copy_decode_states(sched_out, self)
        if copied and self.copy_state_event is not None:
            self.copy_state_event.record()

        if mutate_live_swa_after_copy and seq.state_id != -1:
            # 模拟后续活跃步继续推进修改了 live gpu_states，验证落盘绝不读 live 尾指针
            for tbl in self._states_by_shard.values():
                tbl.set_row_bytes(
                    seq.state_id,
                    bytes([0xEE]) * self.swa_layout.swa_store_total_bytes_kvstore_pad,
                )

        # llm_engine.py:865-866: copy_state_event.synchronize() + do_save_kvcache
        if self.copy_state_event is not None:
            self.copy_state_event.synchronize()
        if use_attached_hooks:
            self.do_save_kvcache(sched_out.scheduled_seqs, sched_out.finished_seqs)
            return None
        if adapter is not None:
            return adapter.do_save_kvcache(
                sched_out.scheduled_seqs,
                sched_out.finished_seqs,
                gpu_blocks=self.driver_worker.cache_engine.gpu_blocks,
                copy_states=self.copy_state,
            )
        return None

    def _simulate_block_forward_writes(
        self,
        *,
        seq: FakeSequence,
        tokens: list[int],
        positions_c: list[int],
        slot_ca: list[int],
        ratio: int,
        cbs: int,
        write_tag: str,
    ) -> set[int]:
        touched_physical: set[int] = set()
        bytes_per_slot = self.block_layout.bytes_per_block // cbs
        assert bytes_per_slot > 0

        for pos, slot in zip(positions_c, slot_ca, strict=True):
            if slot == -1:
                continue
            phys_block = slot // cbs
            slot_in_block = slot % cbs
            touched_physical.add(phys_block)
            off = slot_in_block * bytes_per_slot
            tok_id = tokens[pos] if pos < len(tokens) else -1
            for shard, tbl in self._blocks_by_shard.items():
                payload = _deterministic_token_bytes(
                    tag=f"blk-{write_tag}",
                    shard=shard,
                    layer_idx=0,
                    token_pos=pos,
                    token_id=tok_id,
                    nbytes=bytes_per_slot,
                )
                row_mv = tbl.row_view(phys_block)
                row_mv[off : off + bytes_per_slot] = payload
        return touched_physical

    def _simulate_swa_forward_writes(
        self,
        *,
        seq: FakeSequence,
        tokens: list[int],
        start_pos: int,
        end_pos: int,
        write_tag: str,
    ) -> None:
        if seq.state_id < 0 or self.swa_layout.state_size_to_disk == 0:
            return
        lay = self.swa_layout
        ring_size = lay.swa_block_size_kvstore
        tok_bytes = lay.swa_bytes_per_token
        layer_pad = lay.swa_bytes_per_layer_kvstore_pad
        for shard, tbl in self._states_by_shard.items():
            row_mv = tbl.row_view(seq.state_id)
            for layer_idx in range(lay.swa_store_num_layer):
                layer_base = layer_idx * layer_pad
                for pos in range(start_pos, end_pos):
                    slot = pos % ring_size
                    off = layer_base + slot * tok_bytes
                    row_mv[off : off + tok_bytes] = _deterministic_token_bytes(
                        tag=f"swa-{write_tag}",
                        shard=shard,
                        layer_idx=layer_idx,
                        token_pos=pos,
                        token_id=tokens[pos],
                        nbytes=tok_bytes,
                    )
            # 在 dropped 区写入独特哨兵，验证序列化/反序列化绝不污染 dropped 区
            drop_start = lay.swa_store_total_bytes_kvstore_pad
            drop_len = lay.total_bytes_kvstore - drop_start
            if drop_len > 0:
                row_mv[drop_start : drop_start + drop_len] = bytes([0x5A]) * drop_len


def _make_layouts(
    *,
    layout_id: str = "v41f-fp4-s0",
    shards: tuple[str, ...] = ("s0",),
    extra_state: bool = True,
    swa_store_layers: int = 2,
    swa_drop_layers: int = 1,
    swa_bytes_per_token: int = 18,  # 故意选非 32 对齐宽度以测试每层 32B pad
    bytes_per_block: int = 512,
) -> tuple[BlockPageLayout, SwaStateLayout]:
    block_layout = BlockPageLayout(
        layout_id=f"{layout_id}-blk",
        bytes_per_block=bytes_per_block,
        tokens_per_page=LOGICAL_TOKENS_PER_PAGE,
        shards=shards,
        layer_slices=((0, 0, bytes_per_block // 2), (1, bytes_per_block // 2, bytes_per_block // 2)),
    )
    inf_ring = 134  # 128 window + 6 backtracking
    kv_ring = inf_ring + 128 if extra_state else inf_ring
    swa_layout = SwaStateLayout(
        layout_id=f"{layout_id}-swa",
        swa_store_num_layer=swa_store_layers,
        swa_drop_num_layer=swa_drop_layers,
        swa_block_size_inference=inf_ring,
        swa_block_size_kvstore=kv_ring,
        swa_bytes_per_token=swa_bytes_per_token,
        compress_total_bytes_kvstore=64,
        shards=shards,
    )
    return block_layout, swa_layout


def _make_tokens(length: int, *, seed_offset: int = 100) -> list[int]:
    return [seed_offset + (i * 7 + 3) % 5000 for i in range(length)]


# ---------------------------------------------------------------------------
# 1. Host Staging 与字节布局单元测试
# ---------------------------------------------------------------------------


def test_block_page_roundtrip_mock_and_bytearray() -> None:
    block_layout, _ = _make_layouts(bytes_per_block=512)
    src_mock = MockDeviceTensor(4, 512)
    dst_mock = MockDeviceTensor(4, 512)
    expected = bytes((i * 31 + 7) % 256 for i in range(512))
    src_mock.set_row_bytes(2, expected)

    pool = HostStagingPool(name="blk-test", buffer_bytes=512, max_buffers=2)
    compute_evt = FakeSyncEvent()
    h2d_evt = FakeSyncEvent()

    with pool.acquire(512) as buf:
        view = gather_block_page_to_staging(
            src_mock, 2, block_layout, buf.as_memoryview(512), compute_event=compute_evt
        )
        assert bytes(view) == expected
        scatter_block_page_from_staging(
            view, dst_mock, 3, block_layout, h2d_event=h2d_evt
        )
    assert dst_mock.row_bytes(3) == expected
    assert compute_evt.sync_count == 1
    assert h2d_evt.record_count == 1 and h2d_evt.sync_count == 1

    # 纯 list[bytearray] 兼容
    ba_src = [bytearray(512) for _ in range(3)]
    ba_dst = [bytearray(512) for _ in range(3)]
    ba_src[1][:] = expected
    with pool.acquire(512) as buf:
        view = gather_block_page_to_staging(ba_src, 1, block_layout, buf.as_memoryview(512))
        scatter_block_page_from_staging(view, ba_dst, 2, block_layout)
    assert bytes(ba_dst[2]) == expected

    # DeepInfer BlockManager 保留 block_id=0；默认拒绝 0 号块与长度不符
    with pool.acquire(512) as buf:
        with pytest.raises(ValueError, match="block_id=0"):
            gather_block_page_to_staging(src_mock, 0, block_layout, buf.as_memoryview(512))
        with pytest.raises(ValueError, match="length mismatch"):
            scatter_block_page_from_staging(buf.as_memoryview(256), dst_mock, 1, block_layout)


def test_block_page_and_swa_roundtrip_numpy() -> None:
    np = pytest.importorskip("numpy")
    block_layout, swa_layout = _make_layouts(extra_state=True, bytes_per_block=256)

    src_blocks = np.zeros((4, 256), dtype=np.uint8)
    dst_blocks = np.zeros((4, 256), dtype=np.uint8)
    src_blocks[1] = np.arange(256, dtype=np.uint8)
    staging = memoryview(bytearray(max(256, swa_layout.state_size_to_disk)))

    view = gather_block_page_to_staging(src_blocks, 1, block_layout, staging)
    scatter_block_page_from_staging(view, dst_blocks, 2, block_layout)
    assert dst_blocks[2].tobytes() == src_blocks[1].tobytes()

    src_states = np.arange(3 * swa_layout.total_bytes_kvstore, dtype=np.uint8).reshape(
        3, swa_layout.total_bytes_kvstore
    )
    dst_states = np.full_like(src_states, 0x77)
    swa_view = serialize_swa_state_to_staging(src_states, 1, 384, swa_layout, staging)
    deserialize_swa_state_from_staging(swa_view, dst_states, 2, 384, swa_layout)
    # 再次从 dst_states 序列化应与首次快照完全逐字节一致
    staging2 = memoryview(bytearray(swa_layout.state_size_to_disk))
    reselected = serialize_swa_state_to_staging(dst_states, 2, 384, swa_layout, staging2)
    assert bytes(reselected) == bytes(swa_view)
    # dropped 区保持 0x77 不变
    drop_off = swa_layout.swa_store_total_bytes_kvstore_pad
    assert dst_states[2, drop_off:].tobytes() == bytes([0x77]) * (
        swa_layout.total_bytes_kvstore - drop_off
    )


def _naive_select_state_slice_ref(
    state_row: bytes,
    layout: SwaStateLayout,
    last_hit_position: int,
) -> bytes:
    """逐 token 参照 `3rdparty/deepinfer/.../state_cache.py:37-45` (`select_state_slice_ref`)。"""
    out = bytearray(layout.state_size_to_disk)
    b_kv = layout.swa_block_size_kvstore
    b_inf = layout.swa_block_size_inference
    tok_b = layout.swa_bytes_per_token
    for l_idx in range(layout.swa_store_num_layer):
        src_base = l_idx * layout.swa_bytes_per_layer_kvstore_pad
        dst_base = l_idx * layout.swa_bytes_per_layer_inference_pad
        for pos in range(last_hit_position - b_inf, last_hit_position):
            s_slot = pos % b_kv
            d_slot = pos % b_inf
            s_off = src_base + s_slot * tok_b
            d_off = dst_base + d_slot * tok_b
            out[d_off : d_off + tok_b] = state_row[s_off : s_off + tok_b]
    return bytes(out)


@pytest.mark.parametrize("last_hit_position", [128, 256, 384, 512, 640])
def test_swa_ring_serialization_extra_state_exact_equivalence(last_hit_position: int) -> None:
    """验证 extra-state ring 序列化与官方 `select_state_slice_ref` 逐字节一致且不碰 dropped 区。"""
    _, swa_layout = _make_layouts(extra_state=True, swa_store_layers=3, swa_drop_layers=2)
    assert swa_layout.uses_extra_state_ring
    assert swa_layout.swa_bytes_per_layer_inference_pad > swa_layout.swa_bytes_per_layer_inference

    row_len = swa_layout.total_bytes_kvstore
    src_states = MockDeviceTensor(3, row_len)
    raw = bytes((i * 73 + 19) % 256 for i in range(row_len))
    src_states.set_row_bytes(1, raw)

    staging = memoryview(bytearray(swa_layout.state_size_to_disk))
    serialized = serialize_swa_state_to_staging(
        src_states, 1, last_hit_position, swa_layout, staging
    )
    expected = _naive_select_state_slice_ref(raw, swa_layout, last_hit_position)
    assert bytes(serialized) == expected

    # 反序列化到带哨兵的目标 state slot，再重序列化应完全一致且 dropped 区零改动
    dst_states = MockDeviceTensor(3, row_len, fill_byte=0xCC)
    deserialize_swa_state_from_staging(
        serialized, dst_states, 2, last_hit_position, swa_layout
    )
    drop_off = swa_layout.swa_store_total_bytes_kvstore_pad
    assert dst_states.row_bytes(2)[drop_off:] == bytes([0xCC]) * (row_len - drop_off)

    staging_check = memoryview(bytearray(swa_layout.state_size_to_disk))
    reselected = serialize_swa_state_to_staging(
        dst_states, 2, last_hit_position, swa_layout, staging_check
    )
    assert bytes(reselected) == expected


def test_swa_serialization_without_extra_state_zeros_pad_and_preserves_dropped() -> None:
    _, swa_layout = _make_layouts(extra_state=False, swa_store_layers=2, swa_drop_layers=1)
    assert not swa_layout.uses_extra_state_ring
    row_len = swa_layout.total_bytes_kvstore
    src = MockDeviceTensor(2, row_len, fill_byte=0x33)
    dst = MockDeviceTensor(2, row_len, fill_byte=0x99)

    staging = memoryview(bytearray(swa_layout.state_size_to_disk))
    snap = serialize_swa_state_to_staging(src, 1, 256, swa_layout, staging)
    # 每层末尾 32B pad 必须被清零
    pad_len = swa_layout.swa_bytes_per_layer_inference_pad - swa_layout.swa_bytes_per_layer_inference
    assert pad_len > 0
    for layer_idx in range(swa_layout.swa_store_num_layer):
        base = layer_idx * swa_layout.swa_bytes_per_layer_inference_pad
        assert bytes(snap[base : base + swa_layout.swa_bytes_per_layer_inference]) == (
            bytes([0x33]) * swa_layout.swa_bytes_per_layer_inference
        )
        assert bytes(
            snap[base + swa_layout.swa_bytes_per_layer_inference : base + swa_layout.swa_bytes_per_layer_inference_pad]
        ) == bytes(pad_len)

    deserialize_swa_state_from_staging(snap, dst, 1, 256, swa_layout)
    drop_off = swa_layout.swa_store_total_bytes_kvstore_pad
    assert dst.row_bytes(1)[drop_off:] == bytes([0x99]) * (row_len - drop_off)


def test_host_staging_pool_bounds_reuse_quarantine_and_shutdown() -> None:
    pool = HostStagingPool(name="bounded", buffer_bytes=128, max_buffers=2)
    b0 = pool.acquire(128)
    b1 = pool.acquire(64)
    with pytest.raises(StagingPoolExhaustedError):
        pool.acquire(128)

    # 正常归还后应复用原 buffer_id
    b0.release()
    b2 = pool.acquire(128)
    assert b2.buffer_id == b0.buffer_id

    # 超时隔离：quarantine=True 永久移出空闲表，不可再复用
    b1.release(quarantine=True)
    assert b1.quarantined
    with pytest.raises(RuntimeError):
        b1.as_memoryview(64)
    with pytest.raises(StagingPoolExhaustedError):
        pool.acquire(128)

    # 停机 drain：先停提交，在途释放后再 close 返回 0
    pool.begin_shutdown()
    with pytest.raises(RuntimeError):
        pool.acquire(128)
    b2.release()
    assert pool.close() == 0
    stats = pool.stats()
    assert stats.quarantined == 1 and stats.in_use == 0 and stats.closed


# ---------------------------------------------------------------------------
# 2. 对齐公式、Key 编码与写保护纯函数测试
# ---------------------------------------------------------------------------


def test_checkpoint_and_max_hit_boundaries() -> None:
    # C = ((L - 1) // 128) * 128；C < 128 不保存
    assert compute_prefill_swa_checkpoint(0) is None
    assert compute_prefill_swa_checkpoint(127) is None
    assert compute_prefill_swa_checkpoint(128) is None
    assert compute_prefill_swa_checkpoint(129) == 128
    assert compute_prefill_swa_checkpoint(256) == 128
    assert compute_prefill_swa_checkpoint(257) == 256
    assert compute_prefill_swa_checkpoint(512) == 384
    assert compute_prefill_swa_checkpoint(513) == 512

    # Decode copy_state 对齐
    assert compute_decode_swa_checkpoint(127) is None
    assert compute_decode_swa_checkpoint(128) == 128
    assert compute_decode_swa_checkpoint(261) == 256

    # 读侧命中上限（普通 tail=1 与 YoCo 截断 tail=134）
    assert compute_max_hit_tokens(128, reserved_tail_tokens=1) == 0
    assert compute_max_hit_tokens(129, reserved_tail_tokens=1) == 128
    assert compute_max_hit_tokens(513, reserved_tail_tokens=1) == 512
    assert compute_max_hit_tokens(261, reserved_tail_tokens=134) == 0
    assert compute_max_hit_tokens(262, reserved_tail_tokens=134) == 128
    assert compute_max_hit_tokens(646, reserved_tail_tokens=134) == 512


def test_key_builder_format_chaining_and_anchors() -> None:
    block_layout, swa_layout = _make_layouts(layout_id="v41f-fp4")
    kb = DeepInferKeyBuilder(
        schema_version="v1",
        scope="shared-prod",
        model_revision="deepseek-v4.1-flash-r1",
        block_layout=block_layout,
        swa_layout=swa_layout,
    )
    toks_a = _make_tokens(256, seed_offset=10)
    toks_b = list(toks_a)
    toks_b[0] += 1  # 修改第 0 页第 0 个 token，第 1 页链式 hash 也必须改变

    ha = kb.compute_page_hashes(toks_a, 2)
    hb = kb.compute_page_hashes(toks_b, 2)
    assert ha[0] != hb[0]
    assert ha[1] != hb[1]

    blk_key = kb.block_key(1, ha[1], "s0")
    swa_key = kb.swa_key(256, ha[1], "s0")
    assert blk_key.startswith("deepinfer/v1/shared-prod/deepseek-v4.1-flash-r1/v41f-fp4-blk/block/s0/p1-")
    assert swa_key.startswith("deepinfer/v1/shared-prod/deepseek-v4.1-flash-r1/v41f-fp4-swa/swa/s0/a256-w134-")
    # 确认上游 68f0edbe 对齐表覆盖关键钩子
    for key in ("add_request", "try_allocate_seq", "pe_prepare_save_kvcache", "pe_do_save_kvcache", "do_save_kvcache"):
        assert key in DEEPINFER_68F0EDBE_ANCHORS


def test_mask_prompt_metadata_for_replay_multi_sequence_and_multi_ratio() -> None:
    # seq0: cached_hit_tokens=512，重放 [384, 512) + 后缀 [512, 520)
    # seq1: 无命中（cached_hit_tokens=0），计算 [0, 8)
    s0 = FakeSequence(1, "req-replay", "u1", FakeSequenceData(_make_tokens(520)), cached_hit_tokens=512)
    s1 = FakeSequence(2, "req-cold", "u1", FakeSequenceData(_make_tokens(8)), cached_hit_tokens=0)

    pos_r2 = list(range(384, 520, 2)) + list(range(0, 8, 2))
    slots_r2 = [100 + i for i in range(len(pos_r2))]
    swa_slots = [500 + i for i in range(144)]
    prompt_inputs = {
        "positions_c": {"2": pos_r2},
        "slot_mapping_store_ca": {"2": slots_r2},
        "cu_compressed_seqlens_q": {"2": [0, 68, 72]},
        "slot_mapping_store_swa": list(swa_slots),
    }

    masked = mask_prompt_metadata_for_replay(prompt_inputs, [s0, s1])
    assert masked == 64  # [384, 512) 共 128 / 2 = 64 个压缩槽位被置 -1
    assert all(s == -1 for s in slots_r2[:64])
    assert all(s != -1 for s in slots_r2[64:68])  # [512, 520) 未命中后缀保持可写
    assert all(s != -1 for s in slots_r2[68:72])  # seq1 保持可写
    assert prompt_inputs["slot_mapping_store_swa"] == swa_slots  # SWA 写槽不受影响

    # 直接测单序列 helper
    single_slots = [10, 11, 12, 13]
    assert mask_replay_slot_mapping(single_slots, [508, 510, 512, 514], 512) == 2
    assert single_slots == [-1, -1, 12, 13]


# ---------------------------------------------------------------------------
# 3. 端到端集成测试（FakeDeepInferEngine + 双池 StorageBackend）
# ---------------------------------------------------------------------------


def _build_env(
    *,
    shards: tuple[str, ...] = ("s0",),
    layout_id: str = "v41f-fp4",
    model_revision: str = "v4.1-flash-r1",
    scope: str = "default",
    extra_state: bool = True,
    reserved_tail_tokens: int = 1,
    block_store: FakeStorageBackend | None = None,
    swa_store: FakeStorageBackend | None = None,
    enable_copy_state: bool = True,
) -> tuple[FakeDeepInferEngine, DeepInferKvAdapter, FakeStorageBackend, FakeStorageBackend]:
    block_layout, swa_layout = _make_layouts(
        layout_id=layout_id, shards=shards, extra_state=extra_state
    )
    b_store = block_store if block_store is not None else FakeStorageBackend("block-dram")
    s_store = swa_store if swa_store is not None else FakeStorageBackend("swa-dram")
    engine = FakeDeepInferEngine(
        block_layout, swa_layout, enable_copy_state=enable_copy_state
    )
    cfg = AdapterConfig(
        model_revision=model_revision,
        scope=scope,
        block_layout=block_layout,
        swa_layout=swa_layout,
        reserved_tail_tokens=reserved_tail_tokens,
    )
    adapter = DeepInferKvAdapter(config=cfg, block_store=b_store, swa_store=s_store)
    return engine, adapter, b_store, s_store


def test_e2e_cold_write_and_hot_full_hit_cross_user() -> None:
    """冷写 -> 另一用户共享前缀热命中：block + SWA 全量逐字节一致，仅算未命中后缀。"""
    engine, adapter, b_store, s_store = _build_env(extra_state=True)
    shared_prefix = _make_tokens(512, seed_offset=42)
    prompt_a = shared_prefix + _make_tokens(88, seed_offset=900)  # L = 600 -> C = 512
    prompt_b = shared_prefix + _make_tokens(108, seed_offset=1900)  # L = 620

    # User A 冷启动
    seq_a, read_a = adapter.add_request_with_kv_cache(
        engine,
        user_id="alice",
        request_id="req-a",
        sampling_params={},
        prompt_token_ids=prompt_a,
    )
    assert seq_a is not None and read_a is not None
    assert read_a.mode == RecoveryMode.FULL_RECOMPUTE
    assert seq_a.num_cached_tokens == 0 and seq_a.cached_hit_tokens == 0

    traces_a = engine.run_prefill(seq_a, adapter, write_tag="cold-a")
    assert len(traces_a) == 1
    summary_a = traces_a[0]["write_summary"]
    assert summary_a.block_pages_saved == 4  # [0, 512)
    assert summary_a.swa_checkpoints_saved == 1
    assert summary_a.saved_swa_anchors == {"req-a": 512}
    assert len(b_store.objects) == 4 and len(s_store.objects) == 1

    # 记录 User A 产生的 HBM block 页与 SWA 快照用于逐字节比对
    a_blocks = [
        engine._blocks_by_shard["s0"].row_bytes(seq_a.block_table[p]) for p in range(4)
    ]
    a_swa_snap = bytearray(adapter.config.swa_layout.state_size_to_disk)
    serialize_swa_state_to_staging(
        engine._states_by_shard["s0"],
        seq_a.state_id,
        512,
        adapter.config.swa_layout,
        memoryview(a_swa_snap),
    )

    # User B（跨用户共享前缀）热命中
    h2d_evt = FakeSyncEvent()
    seq_b, read_b = adapter.add_request_with_kv_cache(
        engine,
        user_id="bob",
        request_id="req-b",
        sampling_params={},
        prompt_token_ids=prompt_b,
        h2d_event=h2d_evt,
    )
    assert seq_b is not None and read_b is not None
    assert read_b.mode == RecoveryMode.FULL_HIT
    assert read_b.block_hit_tokens == 512
    assert read_b.swa_anchor == 512
    assert seq_b.cached_hit_tokens == 512
    assert seq_b.num_cached_tokens == 512
    assert seq_b.swa_valid_start == 0
    assert seq_b.state_id > 0 and len(seq_b.block_table) == 5
    assert h2d_evt.sync_count >= 5  # 4 blocks + 1 SWA

    # 逐字节校验加载进 User B HBM 的 4 个 block 页与 SWA stored ring
    for p in range(4):
        assert engine._blocks_by_shard["s0"].row_bytes(seq_b.block_table[p]) == a_blocks[p]
    b_swa_snap = bytearray(adapter.config.swa_layout.state_size_to_disk)
    serialize_swa_state_to_staging(
        engine._states_by_shard["s0"],
        seq_b.state_id,
        512,
        adapter.config.swa_layout,
        memoryview(b_swa_snap),
    )
    assert bytes(b_swa_snap) == bytes(a_swa_snap)

    # 运行 User B prefill：只计算未命中后缀 [512, 620)
    traces_b = engine.run_prefill(seq_b, adapter, write_tag="hot-b")
    assert traces_b[0]["q_start"] == 512
    assert traces_b[0]["seqlen_q"] == 108
    # 512 的 SWA 锚点已存在不重复回写；block 页也未新增满页（620 // 128 == 4）
    assert traces_b[0]["write_summary"].block_pages_saved == 0
    assert traces_b[0]["write_summary"].swa_checkpoints_saved == 0


def test_e2e_chunked_prefill_swa_saved_only_on_last_chunk() -> None:
    """分块 prefill：中间 chunk 只按页写 block KV、绝不写 SWA；仅末 chunk 按 C=((L-1)//128)*128 写 SWA。"""
    engine, adapter, b_store, s_store = _build_env()
    prompt = _make_tokens(600, seed_offset=7)  # 3 chunks of 200 -> 200, 400, 600
    seq, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="req-chunk", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq is not None
    traces = engine.run_prefill(seq, adapter, max_chunk_tokens=200)
    assert len(traces) == 3

    # Chunk 1 [0, 200): 只写 page 0，不写 SWA
    assert traces[0]["is_last_chunk"] is False
    assert traces[0]["prepare_plans"]["req-chunk"].swa_anchor is None
    assert traces[0]["write_summary"].block_pages_saved == 1
    assert traces[0]["write_summary"].swa_checkpoints_saved == 0
    # Chunk 2 [200, 400): 写 pages 1, 2，不写 SWA
    assert traces[1]["is_last_chunk"] is False
    assert traces[1]["prepare_plans"]["req-chunk"].swa_anchor is None
    assert traces[1]["write_summary"].block_pages_saved == 2
    assert traces[1]["write_summary"].swa_checkpoints_saved == 0
    # Chunk 3 [400, 600): 写 page 3 并触发 SWA checkpoint at C=512
    assert traces[2]["is_last_chunk"] is True
    assert traces[2]["prepare_plans"]["req-chunk"].swa_anchor == 512
    assert traces[2]["write_summary"].block_pages_saved == 1
    assert traces[2]["write_summary"].swa_checkpoints_saved == 1
    assert len(b_store.objects) == 4 and len(s_store.objects) == 1


@pytest.mark.parametrize(
    ("length", "expected_blocks", "expected_swa"),
    [(127, 0, 0), (128, 1, 0), (129, 1, 1)],
)
def test_e2e_short_prompt_boundary_127_128_129(
    length: int, expected_blocks: int, expected_swa: int
) -> None:
    """验证 127 / 128 / 129 边界：L=128 写 1 个 block 页但不写 SWA，L=129 在 C=128 写 SWA。"""
    engine, adapter, b_store, s_store = _build_env()
    seq, _ = adapter.add_request_with_kv_cache(
        engine,
        user_id="u",
        request_id=f"req-{length}",
        sampling_params={},
        prompt_token_ids=_make_tokens(length, seed_offset=300 + length),
    )
    assert seq is not None
    engine.run_prefill(seq, adapter)
    assert len(b_store.objects) == expected_blocks
    assert len(s_store.objects) == expected_swa


def test_e2e_block_hit_swa_miss_bounded_replay_protects_hit_blocks() -> None:
    """Block 命中但 SWA miss：执行有界重放 `[L1-128, L1) + unhit suffix`，严格不覆写已命中 block KV。"""
    engine, adapter, b_store, s_store = _build_env(extra_state=True)
    prefix = _make_tokens(512, seed_offset=55)
    prompt_1 = prefix + _make_tokens(88, seed_offset=500)  # L=600 -> pages 0..3 + SWA@512
    seq1, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u1", request_id="req-1", sampling_params={}, prompt_token_ids=prompt_1
    )
    assert seq1 is not None
    engine.run_prefill(seq1, adapter, write_tag="seed")
    assert len(b_store.objects) == 4 and len(s_store.objects) == 1

    # 模拟 SWA 池淘汰/清空，block 池保持完整
    s_store.clear()

    # 请求 2：共享 512 前缀 + 138 新后缀（L=650，跨过 640 形成新页 page 4 与新 SWA@640）
    prompt_2 = prefix + _make_tokens(138, seed_offset=1500)
    seq2, read2 = adapter.add_request_with_kv_cache(
        engine, user_id="u2", request_id="req-2", sampling_params={}, prompt_token_ids=prompt_2
    )
    assert seq2 is not None and read2 is not None
    assert read2.mode == RecoveryMode.BOUNDED_REPLAY
    assert read2.degraded_reason == "swa_miss"
    assert read2.block_hit_tokens == 512
    assert read2.cached_hit_tokens == 512
    assert read2.num_cached_tokens == 384  # L1 - 128
    assert read2.swa_valid_start == 384
    assert read2.swa_anchor is None

    plan = read2.replay_plan
    assert plan is not None
    assert plan.replay_start == 384
    assert plan.replay_tokens == 128
    assert plan.unhit_suffix_start == 512
    assert plan.unhit_suffix_tokens == 138
    assert plan.block_write_start == 512
    assert plan.protected_logical_pages == (0, 1, 2, 3)
    assert plan.protected_physical_block_ids == tuple(seq2.block_table[:4])
    assert plan.replayed_logical_page == 3
    assert plan.replayed_physical_block_id == seq2.block_table[3]

    # 拍下重放前 4 个已命中物理块（尤其是重放段覆盖的 block_table[3]）的字节快照
    blk_tbl = engine._blocks_by_shard["s0"]
    before_hit_blocks = [blk_tbl.row_bytes(bid) for bid in plan.protected_physical_block_ids]
    engine.forward_written_physical_blocks.clear()

    # 执行重放 + 未命中后缀前向（故意用不同 write_tag 放大检测：若任何已命中块被写必立刻暴露）
    traces2 = engine.run_prefill(seq2, adapter, write_tag="replay-overwrite-canary")
    assert traces2[0]["q_start"] == 384
    assert traces2[0]["seqlen_q"] == 266  # 128 replay + 138 unhit suffix
    assert traces2[0]["masked_slots"] == 64  # [384, 512) / ratio=2 = 64 槽位全部屏蔽为 -1

    # 严格断言：4 个已命中物理块均未发生前向写回，且逐字节完全未变
    for bid, before_bytes in zip(plan.protected_physical_block_ids, before_hit_blocks, strict=True):
        assert bid not in traces2[0]["touched_physical_blocks"]
        assert blk_tbl.row_bytes(bid) == before_bytes

    # 仅保存新产生的 page 4（[512, 640)）与重建后的 SWA@640，不重复写已命中的 0..3 页
    summary2 = traces2[0]["write_summary"]
    assert summary2.block_pages_saved == 1
    assert summary2.swa_checkpoints_saved == 1
    assert summary2.saved_swa_anchors == {"req-2": 640}
    assert len(b_store.objects) == 5 and len(s_store.objects) == 1
    assert adapter.get_active_replay_plan("req-2") is None

    # 请求 3 复用 640 前缀：此时 SWA 已重建，应直接 FULL_HIT
    prompt_3 = prompt_2[:640] + _make_tokens(40, seed_offset=2500)
    seq3, read3 = adapter.add_request_with_kv_cache(
        engine, user_id="u3", request_id="req-3", sampling_params={}, prompt_token_ids=prompt_3
    )
    assert seq3 is not None and read3 is not None
    assert read3.mode == RecoveryMode.FULL_HIT
    assert read3.block_hit_tokens == 640 and read3.swa_anchor == 640


def test_e2e_swa_only_hit_is_not_reused() -> None:
    """Block 池清空而 SWA 池仍保留：绝不单独复用 SWA，降级全量重算且不读取 SWA 池。"""
    engine, adapter, b_store, s_store = _build_env()
    prompt = _make_tokens(600, seed_offset=88)
    seq1, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u1", request_id="req-1", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq1 is not None
    engine.run_prefill(seq1, adapter)
    assert len(b_store.objects) == 4 and len(s_store.objects) == 1

    # 清空 block 池，保留 SWA 池
    b_store.clear()
    s_store.get_calls.clear()
    s_store.exists_calls.clear()

    seq2, read2 = adapter.add_request_with_kv_cache(
        engine, user_id="u2", request_id="req-2", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq2 is not None and read2 is not None
    assert read2.mode == RecoveryMode.FULL_RECOMPUTE
    assert read2.block_hit_tokens == 0
    assert read2.swa_anchor is None
    assert seq2.num_cached_tokens == 0 and seq2.cached_hit_tokens == 0 and seq2.swa_valid_start == 0
    assert s_store.get_calls == [] and s_store.exists_calls == []


def test_e2e_error_degradation_evict_race_and_quarantine() -> None:
    """覆盖读侧/写侧全类异常降级：错误单独计数不记为 miss，超时隔离 buffer，不崩溃推理。"""
    engine, adapter, b_store, s_store = _build_env()
    prompt = _make_tokens(600, seed_offset=123)
    seq0, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u0", request_id="seed", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq0 is not None
    engine.run_prefill(seq0, adapter)

    # (a) block exists 抛连接异常 -> FULL_RECOMPUTE，错误计数 +1，不计入 cold_misses
    cold_before = adapter.metrics.cold_misses
    b_store.fail_exists_exc = ConnectionError("block master unreachable")
    seq_a, read_a = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="err-probe", sampling_params={}, prompt_token_ids=prompt
    )
    b_store.fail_exists_exc = None
    assert seq_a is not None and read_a is not None
    assert read_a.mode == RecoveryMode.FULL_RECOMPUTE
    assert read_a.degraded_reason == "block_probe_error"
    assert adapter.metrics.block_read_errors == 1
    assert adapter.metrics.cold_misses == cold_before

    # (b) block get_into 超时 -> FULL_RECOMPUTE 且对应 staging buffer 被 quarantine
    b_store.fail_get_exc = TimeoutError("block rdma timeout")
    seq_b, read_b = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="err-timeout", sampling_params={}, prompt_token_ids=prompt
    )
    b_store.fail_get_exc = None
    assert seq_b is not None and read_b is not None
    assert read_b.mode == RecoveryMode.FULL_RECOMPUTE
    assert read_b.degraded_reason == "block_read_timeout"
    assert adapter.block_staging_pool.stats().quarantined == 1

    # (c) SWA get_into 超时 -> 保留已加载 block 退化为 BOUNDED_REPLAY，单独计 swa_read_errors 而非 swa_misses
    swa_misses_before = adapter.metrics.swa_misses
    s_store.fail_get_exc = TimeoutError("swa master timeout")
    seq_c, read_c = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="err-swa-timeout", sampling_params={}, prompt_token_ids=prompt
    )
    s_store.fail_get_exc = None
    assert seq_c is not None and read_c is not None
    assert read_c.mode == RecoveryMode.BOUNDED_REPLAY
    assert read_c.degraded_reason == "swa_read_timeout"
    assert read_c.block_hit_tokens == 512 and read_c.num_cached_tokens == 384
    assert adapter.metrics.swa_read_errors == 1
    assert adapter.metrics.swa_misses == swa_misses_before
    assert adapter.swa_staging_pool is not None
    assert adapter.swa_staging_pool.stats().quarantined == 1

    # (d) 探测与读取之间第 2 页被淘汰 -> 截断为已加载连续前缀 [0, 256)，按 SWA 实际状态恢复
    hashes = adapter.keys.compute_page_hashes(prompt, 4)
    page2_key = adapter.keys.block_key(2, hashes[2], "s0")
    b_store.evict_on_get_keys.add(page2_key)
    seq_d, read_d = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="evict-race", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq_d is not None and read_d is not None
    assert read_d.block_hit_tokens == 256
    assert read_d.mode == RecoveryMode.BOUNDED_REPLAY  # SWA 只存在 512，256 处 miss -> replay [128, 256)
    assert read_d.num_cached_tokens == 128
    assert adapter.metrics.block_evict_races == 1

    # (e) Scheduler.try_allocate_seq 返回 False -> 优雅降级 FULL_RECOMPUTE
    engine.scheduler.fail_try_allocate = True
    seq_e, read_e = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="alloc-full", sampling_params={}, prompt_token_ids=prompt
    )
    engine.scheduler.fail_try_allocate = False
    assert seq_e is not None and read_e is not None
    assert read_e.mode == RecoveryMode.FULL_RECOMPUTE
    assert read_e.degraded_reason == "try_allocate_seq_failed"
    assert adapter.metrics.alloc_declined == 1

    # (f) 写侧两池均抛错 -> 不抛异常中断推理，写错误独立计数
    b_store.fail_put_exc = OSError("block pool full")
    s_store.fail_put_exc = OSError("swa pool full")
    fresh_prompt = _make_tokens(300, seed_offset=9999)
    seq_f, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="write-err", sampling_params={}, prompt_token_ids=fresh_prompt
    )
    assert seq_f is not None
    traces_f = engine.run_prefill(seq_f, adapter)
    b_store.fail_put_exc = None
    s_store.fail_put_exc = None
    assert traces_f[0]["write_summary"].block_errors == 2  # pages 0, 1
    assert traces_f[0]["write_summary"].swa_errors == 1
    assert seq_f.num_cached_tokens == 300  # 推理照常完成


def test_e2e_multi_shard_completeness_and_layout_isolation() -> None:
    """多 shard 完整性校验（缺任一 shard 即判未就绪）与 layout-id / model-revision / scope 隔离。"""
    b_store = FakeStorageBackend("shared-block")
    s_store = FakeStorageBackend("shared-swa")
    engine, adapter, _, _ = _build_env(
        shards=("tp0", "tp1"),
        layout_id="v41f-tp2-v1",
        model_revision="v4.1-flash-revA",
        scope="tenant-a",
        block_store=b_store,
        swa_store=s_store,
    )
    prompt = _make_tokens(600, seed_offset=77)
    seq1, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u1", request_id="ms-1", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq1 is not None
    engine.run_prefill(seq1, adapter)
    assert len(b_store.objects) == 8  # 4 pages × 2 shards
    assert len(s_store.objects) == 2  # 1 anchor × 2 shards

    # 全 shard 就绪 -> FULL_HIT 且每个 shard 字节完全一致
    seq2, read2 = adapter.add_request_with_kv_cache(
        engine, user_id="u2", request_id="ms-2", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq2 is not None and read2 is not None
    assert read2.mode == RecoveryMode.FULL_HIT and read2.block_hit_tokens == 512
    for shard in ("tp0", "tp1"):
        for p in range(4):
            assert engine._blocks_by_shard[shard].row_bytes(seq2.block_table[p]) == (
                engine._blocks_by_shard[shard].row_bytes(seq1.block_table[p])
            )

    # 隔离校验：不同 layout_id / model_revision / scope / extra_input_digest 均不得命中
    for override in (
        {"layout_id": "v41f-tp2-v2"},
        {"model_revision": "v4.1-flash-revB"},
        {"scope": "tenant-b"},
    ):
        iso_engine, iso_adapter, _, _ = _build_env(
            shards=("tp0", "tp1"),
            layout_id=override.get("layout_id", "v41f-tp2-v1"),
            model_revision=override.get("model_revision", "v4.1-flash-revA"),
            scope=override.get("scope", "tenant-a"),
            block_store=b_store,
            swa_store=s_store,
        )
        _, iso_read = iso_adapter.add_request_with_kv_cache(
            iso_engine,
            user_id="u",
            request_id="iso",
            sampling_params={},
            prompt_token_ids=prompt,
        )
        assert iso_read is not None and iso_read.mode == RecoveryMode.FULL_RECOMPUTE

    _, mm_read = adapter.add_request_with_kv_cache(
        engine,
        user_id="u",
        request_id="mm-diff",
        sampling_params={},
        prompt_token_ids=prompt,
        extra_input_digest="img-sha256-deadbeef",
    )
    assert mm_read is not None and mm_read.mode == RecoveryMode.FULL_RECOMPUTE

    # 删除 SWA 锚点的 tp1 分片 -> SWA 残缺不可发布，触发 BOUNDED_REPLAY
    hashes = adapter.keys.compute_page_hashes(prompt, 4)
    del s_store.objects[adapter.keys.swa_key(512, hashes[3], "tp1")]
    seq3, read3 = adapter.add_request_with_kv_cache(
        engine, user_id="u3", request_id="ms-swa-partial", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq3 is not None and read3 is not None
    assert read3.mode == RecoveryMode.BOUNDED_REPLAY and read3.block_hit_tokens == 512

    # 再删除 block page 2 的 tp1 分片 -> block 命中截断在 page 2（L1=256）
    del b_store.objects[adapter.keys.block_key(2, hashes[2], "tp1")]
    seq4, read4 = adapter.add_request_with_kv_cache(
        engine, user_id="u4", request_id="ms-blk-partial", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq4 is not None and read4 is not None
    assert read4.block_hit_tokens == 256
    assert read4.mode == RecoveryMode.BOUNDED_REPLAY and read4.num_cached_tokens == 128


def test_e2e_decode_copy_state_checkpoint_and_attached_hooks() -> None:
    """Decode 跨 128 边界用 `copy_state` 副本落盘，绝不读活跃 `gpu_states` 尾指针；验证 `attach_to_llm_engine`。"""
    engine, adapter, b_store, s_store = _build_env(extra_state=True, enable_copy_state=True)
    attach_to_llm_engine(engine, adapter)

    # Prefill L=150 -> 保存 page 0 与 SWA@128
    prompt = _make_tokens(150, seed_offset=400)
    seq1, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u1", request_id="dec-1", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq1 is not None
    engine.run_prefill(seq1, adapter, use_attached_hooks=True)
    assert len(b_store.objects) == 1 and len(s_store.objects) == 1

    # Decode 生成 109 个 token（总长 259，模拟跨 256 边界后 overshoot 3 个 token），
    # 并在 copy_state 之后刻意破坏 live gpu_states 验证落盘来源确为 copy_state
    decode_tokens = _make_tokens(109, seed_offset=7000)
    engine.run_decode_step(
        seq1,
        decode_tokens,
        adapter,
        finish=True,
        mutate_live_swa_after_copy=True,
        use_attached_hooks=True,
    )
    assert seq1.last_copy_state_token_idx == 259
    assert len(b_store.objects) == 2  # page 0 + page 1 ([128, 256))
    assert len(s_store.objects) == 2  # SWA@128 + decode SWA@256
    assert adapter.metrics.decode_swa_checkpoints_saved == 1

    # 取 copy_state 在锚点 256 处的预期快照
    expected_256 = bytearray(adapter.config.swa_layout.state_size_to_disk)
    serialize_swa_state_to_staging(
        engine._copy_states_by_shard["s0"],
        seq1.state_id,
        256,
        adapter.config.swa_layout,
        memoryview(expected_256),
    )

    # 下一次请求带全部 259 token + 新尾缀 -> 在 256 处 FULL_HIT，且恢复的是 copy_state 而非被污染的 0xEE
    followup = prompt + decode_tokens + _make_tokens(20, seed_offset=8000)
    seq2, read2 = adapter.add_request_with_kv_cache(
        engine, user_id="u2", request_id="dec-2", sampling_params={}, prompt_token_ids=followup
    )
    assert seq2 is not None and read2 is not None
    assert read2.mode == RecoveryMode.FULL_HIT
    assert read2.block_hit_tokens == 256 and read2.swa_anchor == 256

    restored_256 = bytearray(adapter.config.swa_layout.state_size_to_disk)
    serialize_swa_state_to_staging(
        engine._states_by_shard["s0"],
        seq2.state_id,
        256,
        adapter.config.swa_layout,
        memoryview(restored_256),
    )
    assert bytes(restored_256) == bytes(expected_256)
    assert adapter.close() == (0, 0)


def test_e2e_yoco_truncation_reserved_tail_134_cap() -> None:
    """V4.1-Flash YoCo 截断模式：`reserved_tail_tokens=134` 限制最大命中 <= L - 134。"""
    engine, adapter, b_store, s_store = _build_env(reserved_tail_tokens=134)
    # 先冷写 600 token（生成 pages 0..3 与 SWA@512）
    prompt_long = _make_tokens(600, seed_offset=21)
    seq1, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u1", request_id="yoco-1", sampling_params={}, prompt_token_ids=prompt_long
    )
    assert seq1 is not None
    engine.run_prefill(seq1, adapter)
    assert len(b_store.objects) == 4 and len(s_store.objects) == 1

    # 请求 2 长度 513：虽然 4 页都在池里，但 YoCo 要求留 134 尾 token -> max_hit = ((513-134)//128)*128 = 256
    prompt_513 = prompt_long[:513]
    seq2, read2 = adapter.add_request_with_kv_cache(
        engine, user_id="u2", request_id="yoco-2", sampling_params={}, prompt_token_ids=prompt_513
    )
    assert seq2 is not None and read2 is not None
    assert read2.block_hit_tokens == 256
    assert read2.mode == RecoveryMode.BOUNDED_REPLAY  # SWA 在 512，256 处 miss -> replay [128, 256)
    assert read2.num_cached_tokens == 128
    assert read2.swa_valid_start == 128

    # 请求 3 长度 646（512 + 134）：刚好允许完整命中 512 + SWA@512
    prompt_646 = prompt_long[:512] + _make_tokens(134, seed_offset=3333)
    seq3, read3 = adapter.add_request_with_kv_cache(
        engine, user_id="u3", request_id="yoco-3", sampling_params={}, prompt_token_ids=prompt_646
    )
    assert seq3 is not None and read3 is not None
    assert read3.mode == RecoveryMode.FULL_HIT
    assert read3.block_hit_tokens == 512 and read3.swa_anchor == 512


def test_v41_flash_state_layout_from_gpu_cache_interface_and_no_copy_state_guard() -> None:
    """校验 V4.1-Flash 真实字节口径（20×134×528 = 1,415,040 B）及无 copy_state 时不读活跃环。"""

    class _MockGPUCacheInterface:
        cache_info_ready = True
        swa_store_num_layer = 20
        swa_drop_num_layer = 20
        swa_block_size_inference = 134
        swa_block_size_kvstore = 134 + 128
        swa_bytes_per_layer_inference = 134 * 528
        swa_drop_total_bytes_inference_pad = 20 * (134 * 528)
        dropped_bytes_inference = 20 * (134 * 528) + 4096

    layout = SwaStateLayout.from_gpu_cache_interface("v41f-mxfp8", _MockGPUCacheInterface)
    assert layout.state_size_to_disk == 1_415_040
    assert layout.swa_bytes_per_token == 528
    assert layout.swa_store_num_layer == 20
    assert layout.swa_drop_num_layer == 20
    assert layout.compress_total_bytes_kvstore == 4096
    assert layout.uses_extra_state_ring

    # 未启用 copy_state 时，decode 结束只保存满页 block，绝不从 live gpu_states 写 SWA
    engine, adapter, b_store, s_store = _build_env(enable_copy_state=False)
    prompt = _make_tokens(150, seed_offset=600)
    seq, _ = adapter.add_request_with_kv_cache(
        engine, user_id="u", request_id="no-copy", sampling_params={}, prompt_token_ids=prompt
    )
    assert seq is not None
    engine.run_prefill(seq, adapter)
    assert len(b_store.objects) == 1 and len(s_store.objects) == 1

    # 未跨 256 边界：copy_decode_states 返回 False
    assert adapter.copy_decode_states(FakeSchedulerOutputs([seq], [], prompt_run=False), engine) is False
    summary = engine.run_decode_step(seq, _make_tokens(110, seed_offset=6100), adapter, finish=True)
    assert summary.block_pages_saved == 1  # page 1 ([128, 256)) 正常落盘
    assert summary.swa_checkpoints_saved == 0  # 无 copy_state 副本，绝不用 live 尾指针落盘 SWA
    assert len(b_store.objects) == 2 and len(s_store.objects) == 1

