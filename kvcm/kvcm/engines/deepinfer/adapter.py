"""DeepInfer 官方 `68f0edbe` 读写薄适配层（双 DRAM 池 + Host Staging）。

本模块面向 `3rdparty/deepinfer@68f0edbe7f273b2465303b014a5b763b0d3643df`，
不引入 `torch` / `torch_npu` / `kvcm` daemon / `KvOps` 运行时依赖，仅依赖同目录的
`store.py::StorageBackend` 与 `staging.py`。

## 上游 `3rdparty/deepinfer@68f0edbe` 符号与行号对齐表（Phase 2 A5 联调基准）

| 适配边界 | 上游文件与行号 | 符号与语义 |
|---|---|---|
| 读侧入队前构造 | `deepinfer/engine/llm_engine.py:495-657` | `LLMEngine.add_request(..., enqueue=False)`：构造 `WAITING` 态 `Sequence` 且暂不入 `scheduler.waiting` |
| 读侧预分配 HBM/State | `csrc/engine/block_manager.hpp:203-225`、`csrc/engine/pybind_scheduler.cpp:91-99` | `Scheduler.try_allocate_seq(seq)`：原子分配 `seq.cache.block_table` 与 `seq.cache.state_id` |
| 读侧入队调度 | `csrc/engine/scheduler.hpp:146-153`、`csrc/engine/pybind_scheduler.cpp:99` | `Scheduler.add_sequence(seq)`：校验/H2D 完成并发布字段后入队 |
| 序列缓存字段 | `csrc/engine/sequence.hpp:201-229`、`csrc/engine/pybind_sequence.cpp:120-136` | `Sequence.cached_hit_tokens` / `num_cached_tokens` / `swa_valid_start` / `state_id` / `last_copy_state_token_idx` / `chunked_rest_len` / `total_inflight_tokens` |
| SWA 有界重放窗口裁剪 | `csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:403-411,652-662` | `make_swa_block_load_plan` 与 `kv_swa_full_index_pivots`：用 `swa_valid_start` 清零/截断 `[0, swa_valid_start)` 历史 |
| 有界重放 block 写保护 | `csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:64-68`、`deepinfer/model_executor/layers/tilelang_ops/store_kv_cache.py:48` | `slot_mapping_store_ca` 置 `-1`（官方 no-write sentinel）跳过已命中 `[0, cached_hit_tokens)` 的 block 写回 |
| Prefill 保存准备 hook | `deepinfer/engine/llm_engine.py:847,868` | `LLMEngine.pe_prepare_save_kvcache(scheduled, finished)`（`pre_sampler_sync` 内调用） |
| Prefill 落盘执行 hook | `deepinfer/engine/llm_engine.py:850,1008` | `LLMEngine.pe_do_save_kvcache(scheduled, finished)`（`post_process` 内、`_process_model_outputs` 之前调用） |
| Decode 状态拷贝 hook | `deepinfer/engine/llm_engine.py:816-827,840-842,955-956` | `LLMEngine.do_copy_state` / `copy_decode_states` + `copy_state_event.record()` |
| Decode 落盘执行 hook | `deepinfer/engine/llm_engine.py:844,865-866` | `LLMEngine.do_save_kvcache(scheduled, finished)`（`pre_sampler_sync` 中 `copy_state_event.synchronize()` 之后调用） |
| 物理块与 SWA Ring 布局 | `deepinfer/worker/cache_engine.py:34,160-246,709-794,884-900`、`deepinfer/model_executor/layers/tilelang_ops/state_cache.py:37-45,73-81` | `KVSTORE_GRAIN=128`、`StateBlock`、`GPUCacheInterface::{select_state_slice_to_store,load_state_from_store_to_prefill_cache}`、`select_state_slice_ref`/`load_state_to_cache_ref` |

## Phase 2 上 A5 真机联调的两处上游衔接点（官方 `68f0edbe` 开源树现存缺口）

1. `csrc/engine/pybind_sequence.cpp:111-141`：官方 `Sequence` C++ 结构体已有
   `seq.cache.block_table`（`csrc/engine/sequence.hpp:207`），但尚未导出为 Python 只读属性。
   真机接线时可补充 1 行 `bind_sequence_readonly(sequence, "block_table", ...)` 或向本适配层传入
   `block_table_getter`。
2. `csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:64-68`：开源 `update_common_v4` 从
   `q_start = seqlen_k - seqlen_q` 填充 `slot_mapping_store_ca`，未按 `cached_hit_tokens` 屏蔽。
   有界重放（`num_cached_tokens = L1 - 128 < cached_hit_tokens = L1`）时，须在 `prepare_prompt_v4`
   后调用本模块的 `mask_prompt_metadata_for_replay`（或在 C++ 第 66 行加
   `if (j * n < cached_hit_tokens) p_slot_st[i_cq] = -1;`），保证 `[L1 - 128, L1)` 仅重建 SWA，
   绝不覆写已命中的 block KV。
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from kvcm.engines.deepinfer.staging import (
    LOGICAL_TOKENS_PER_PAGE,
    BlockPageLayout,
    HostStagingPool,
    RecordableEvent,
    StagingPoolExhaustedError,
    SwaStateLayout,
    SyncEvent,
    deserialize_swa_state_from_staging,
    gather_block_page_to_staging,
    resolve_shard_tables,
    scatter_block_page_from_staging,
    serialize_swa_state_to_staging,
    zero_swa_stored_region,
)
from kvcm.engines.deepinfer.store import StorageBackend

DEEPINFER_BASELINE_COMMIT = "68f0edbe7f273b2465303b014a5b763b0d3643df"

DEEPINFER_68F0EDBE_ANCHORS: dict[str, str] = {
    "add_request": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:495-657",
    "try_allocate_seq": "3rdparty/deepinfer/csrc/engine/block_manager.hpp:203-225",
    "pybind_try_allocate_seq": "3rdparty/deepinfer/csrc/engine/pybind_scheduler.cpp:91-99",
    "add_sequence": "3rdparty/deepinfer/csrc/engine/scheduler.hpp:146-153",
    "schedule_prefill": "3rdparty/deepinfer/csrc/engine/scheduler.hpp:396-598",
    "sequence_kv_state": "3rdparty/deepinfer/csrc/engine/sequence.hpp:201-229",
    "pybind_sequence": "3rdparty/deepinfer/csrc/engine/pybind_sequence.cpp:111-141",
    "do_copy_state": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:816-827",
    "copy_decode_states": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:840-842,955-956",
    "do_save_kvcache": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:844,865-866",
    "pe_prepare_save_kvcache": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:847,868",
    "pe_do_save_kvcache": "3rdparty/deepinfer/deepinfer/engine/llm_engine.py:850,1008",
    "swa_valid_start_pivots": "3rdparty/deepinfer/csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:403-411,652-662",
    "slot_mapping_store_ca": "3rdparty/deepinfer/csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:42-104",
    "store_kv_cache_sentinel": "3rdparty/deepinfer/deepinfer/model_executor/layers/tilelang_ops/store_kv_cache.py:48",
    "state_block": "3rdparty/deepinfer/deepinfer/worker/cache_engine.py:160-246",
    "state_slice_select_load": "3rdparty/deepinfer/deepinfer/worker/cache_engine.py:709-794",
    "state_ring_ref": "3rdparty/deepinfer/deepinfer/model_executor/layers/tilelang_ops/state_cache.py:37-45,73-81",
    "allocate_gpu_cache": "3rdparty/deepinfer/deepinfer/worker/cache_engine.py:884-900",
}

_NON_CLEAN_FINISH_NAMES = frozenset(
    {
        "FINISHED_ABORTED",
        "FINISHED_IGNORED",
        "FINISHED_PREEMPTED",
        "FINISHED_SO_FAILED",
        "FINISHED_VE_FAILED",
    }
)


def _validate_key_segment(name: str, value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty, trimmed string")
    if "/" in value or "\x00" in value:
        raise ValueError(f"{name} must not contain '/' or NUL: {value!r}")


# ---------------------------------------------------------------------------
# 对齐与命中上限纯函数（严格对应 DESIGN.md §1.2 与 DeepInfer 契约）
# ---------------------------------------------------------------------------


def compute_prefill_swa_checkpoint(prompt_len: int) -> int | None:
    """最后一个 prefill chunk 的 SWA checkpoint 锚点：`C = ((L - 1) // 128) * 128`。

    留出序列末尾 1 个 token 后向下对齐到 128；`C < 128`（即 `L <= 128`）返回 `None` 不保存。
    """
    if prompt_len <= LOGICAL_TOKENS_PER_PAGE:
        return None
    anchor = ((prompt_len - 1) // LOGICAL_TOKENS_PER_PAGE) * LOGICAL_TOKENS_PER_PAGE
    return anchor if anchor >= LOGICAL_TOKENS_PER_PAGE else None


def compute_decode_swa_checkpoint(last_copy_state_token_idx: int) -> int | None:
    """Decode 请求结束时使用的对齐锚点：基于 `copy_state` 副本记录的 `last_copy_state_token_idx`。"""
    if last_copy_state_token_idx < LOGICAL_TOKENS_PER_PAGE:
        return None
    return (last_copy_state_token_idx // LOGICAL_TOKENS_PER_PAGE) * LOGICAL_TOKENS_PER_PAGE


def compute_max_hit_tokens(
    prompt_len: int,
    *,
    reserved_tail_tokens: int = 1,
    lookahead_tokens: int = 1,
) -> int:
    """计算允许复用的最大连续 block 前缀长度（128 的整数倍）。

    - 至少留出 `max(reserved_tail_tokens, lookahead_tokens, 1)` 个未命中尾部 token
      （满足 `scheduler.hpp:509` `seq_workload >= lookahead_tokens` 及末 token 采样）。
    - 开启 V4.1-Flash YoCo 截断时，`reserved_tail_tokens` 设为 134（128 window + 6 backtracking，
      见 `doc/inference_deployment_qa.md:245`）。
    """
    tail = max(reserved_tail_tokens, lookahead_tokens, 1)
    if prompt_len <= tail:
        return 0
    return ((prompt_len - tail) // LOGICAL_TOKENS_PER_PAGE) * LOGICAL_TOKENS_PER_PAGE


# ---------------------------------------------------------------------------
# Key 编码（DESIGN.md §5：确定性 SHA-256 链式哈希，不含 user_id/session_id）
# ---------------------------------------------------------------------------


class DeepInferKeyBuilder:
    """按 `DESIGN.md` §5 逻辑结构生成稳定、确定性的 block/SWA 对象键。

    键结构：
        `deepinfer/<schema>/<scope>/<model-revision>/<layout-id>/<kind>/<shard>/<logical-id>`

    约束：
    - 同 `scope` 内允许跨 user/session 共享前缀，不把 `user_id`/`session_id` 放入 key；
    - 使用 SHA-256 链式哈希，绝不使用 Python 随机化 `hash()`，也不把原始 prompt 放入 key；
    - block 的 `logical-id` 绑定页号 + 该位置完整前缀链哈希；
    - SWA 的 `logical-id` 绑定锚点绝对位置 + 完整前缀链哈希 + 窗口/有效范围参数。
    """

    def __init__(
        self,
        *,
        schema_version: str,
        scope: str,
        model_revision: str,
        block_layout: BlockPageLayout,
        swa_layout: SwaStateLayout,
        extra_salt: str = "",
    ) -> None:
        _validate_key_segment("schema_version", schema_version)
        _validate_key_segment("scope", scope)
        _validate_key_segment("model_revision", model_revision)
        _validate_key_segment("block_layout.layout_id", block_layout.layout_id)
        _validate_key_segment("swa_layout.layout_id", swa_layout.layout_id)
        for shard in block_layout.shards:
            _validate_key_segment("block shard", shard)
        for shard in swa_layout.shards:
            _validate_key_segment("swa shard", shard)

        self.schema_version = schema_version
        self.scope = scope
        self.model_revision = model_revision
        self.block_layout = block_layout
        self.swa_layout = swa_layout
        self._extra_salt_bytes = extra_salt.encode("utf-8")

    def compute_page_hashes(
        self,
        token_ids: Sequence[int],
        num_pages: int | None = None,
        *,
        extra_input_digest: str = "",
    ) -> list[bytes]:
        """计算前 `num_pages` 个完整 128-token 页的链式 SHA-256 摘要列表。"""
        max_full = len(token_ids) // LOGICAL_TOKENS_PER_PAGE
        count = max_full if num_pages is None else min(num_pages, max_full)
        if count <= 0:
            return []

        extra_bytes = extra_input_digest.encode("utf-8")
        prev = hashlib.sha256(
            b"deepinfer-chain-root\x00"
            + self._extra_salt_bytes
            + b"\x00"
            + extra_bytes
        ).digest()

        hashes: list[bytes] = []
        pack_page = struct.Struct(f"<I{LOGICAL_TOKENS_PER_PAGE}i").pack
        for page_idx in range(count):
            start = page_idx * LOGICAL_TOKENS_PER_PAGE
            end = start + LOGICAL_TOKENS_PER_PAGE
            page_tokens = [int(t) for t in token_ids[start:end]]
            h = hashlib.sha256()
            h.update(b"deepinfer-block-page\x00")
            h.update(prev)
            h.update(pack_page(page_idx, *page_tokens))
            prev = h.digest()
            hashes.append(prev)
        return hashes

    def block_key(self, page_index: int, page_hash: bytes, shard: str) -> str:
        logical_id = f"p{page_index}-{page_hash.hex()[:32]}"
        return (
            f"deepinfer/{self.schema_version}/{self.scope}/{self.model_revision}/"
            f"{self.block_layout.layout_id}/block/{shard}/{logical_id}"
        )

    def swa_key(self, anchor_tokens: int, anchor_page_hash: bytes, shard: str) -> str:
        if anchor_tokens < LOGICAL_TOKENS_PER_PAGE or anchor_tokens % LOGICAL_TOKENS_PER_PAGE != 0:
            raise ValueError(f"invalid SWA anchor_tokens: {anchor_tokens}")
        h = hashlib.sha256()
        h.update(b"deepinfer-swa-ckpt\x00")
        h.update(anchor_page_hash)
        h.update(
            struct.pack(
                "<IIII",
                anchor_tokens,
                self.swa_layout.swa_block_size_inference,
                self.swa_layout.swa_store_num_layer,
                self.swa_layout.swa_bytes_per_token,
            )
        )
        logical_id = (
            f"a{anchor_tokens}-w{self.swa_layout.swa_block_size_inference}-"
            f"{h.hexdigest()[:32]}"
        )
        return (
            f"deepinfer/{self.schema_version}/{self.scope}/{self.model_revision}/"
            f"{self.swa_layout.layout_id}/swa/{shard}/{logical_id}"
        )


# ---------------------------------------------------------------------------
# 适配层配置、计划、返回结果与指标
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdapterConfig:
    """DeepInfer 薄适配层配置（block / SWA 两路各自独立缓冲池与布局）。"""

    model_revision: str
    block_layout: BlockPageLayout
    swa_layout: SwaStateLayout
    scope: str = "default"
    schema_version: str = "v1"
    extra_salt: str = ""
    reserved_tail_tokens: int = 1
    lookahead_tokens: int = 1
    max_block_staging_buffers: int = 8
    max_swa_staging_buffers: int = 4
    save_on_decode: bool = True
    skip_existing_on_save: bool = True
    allow_zero_block_id: bool = False

    def __post_init__(self) -> None:
        if self.reserved_tail_tokens < 1:
            raise ValueError("reserved_tail_tokens must be >= 1")
        if self.lookahead_tokens < 1:
            raise ValueError("lookahead_tokens must be >= 1")


class RecoveryMode(str, Enum):
    """读侧恢复决策。"""

    FULL_HIT = "full_hit"
    BOUNDED_REPLAY = "bounded_replay"
    FULL_RECOMPUTE = "full_recompute"


@dataclass(frozen=True)
class BoundedReplayPlan:
    """Block 命中但 SWA miss 时的官方 encoder bounded replay 执行计划。

    不变式：
    - `replay_start == hit_block_tokens - 128`（回退最后 1 个 128-token 页）
    - `seq.cached_hit_tokens == hit_block_tokens`
    - `seq.num_cached_tokens == replay_start`
    - `seq.swa_valid_start == replay_start`
    - 逻辑页 `[0, hit_block_tokens // 128)` 及其物理块 `protected_physical_block_ids`
      均为只读保护态，前向重放 `[replay_start, hit_block_tokens)` 仅重建 SWA，
      必须通过 `mask_replay_slot_mapping` 将 `pos < block_write_start` 的
      `slot_mapping_store_ca` 置 `-1`，严禁覆写已命中的 block KV。
    """

    hit_block_tokens: int
    replay_start: int
    replay_tokens: int
    unhit_suffix_start: int
    unhit_suffix_tokens: int
    block_write_start: int
    protected_logical_pages: tuple[int, ...]
    protected_physical_block_ids: tuple[int, ...]
    replayed_logical_page: int
    replayed_physical_block_id: int


@dataclass(frozen=True)
class ReadResult:
    """读侧查询与加载结果。"""

    request_id: str
    mode: RecoveryMode
    prompt_len: int
    block_hit_tokens: int
    num_cached_tokens: int
    cached_hit_tokens: int
    swa_valid_start: int
    swa_anchor: int | None = None
    replay_plan: BoundedReplayPlan | None = None
    degraded_reason: str | None = None


@dataclass(frozen=True)
class PrefillSavePlan:
    """`pe_prepare_save_kvcache` 捕获、`pe_do_save_kvcache` 执行的落盘计划。"""

    request_id: str
    prompt_len: int
    effective_pos: int
    is_last_chunk: bool
    pages_to_save: tuple[int, ...]
    block_table_snapshot: tuple[int, ...]
    state_id: int
    swa_anchor: int | None
    page_hashes: tuple[bytes, ...]
    extra_input_digest: str = ""


@dataclass(frozen=True)
class WriteSummary:
    """单次 `pe_do_save_kvcache` / `do_save_kvcache` 的落盘统计。"""

    block_pages_saved: int = 0
    block_pages_skipped: int = 0
    block_errors: int = 0
    swa_checkpoints_saved: int = 0
    swa_errors: int = 0
    saved_swa_anchors: dict[str, int] = field(default_factory=dict)


@dataclass
class AdapterMetrics:
    """读写可观测指标：错误单独计数，绝不改写为 `StorageBackend` miss（DESIGN.md §4）。"""

    read_requests: int = 0
    full_hits: int = 0
    bounded_replays: int = 0
    cold_misses: int = 0
    alloc_declined: int = 0
    read_degraded_errors: int = 0
    block_pages_loaded: int = 0
    block_evict_races: int = 0
    block_read_errors: int = 0
    swa_loaded: int = 0
    swa_misses: int = 0
    swa_read_errors: int = 0
    block_pages_saved: int = 0
    block_pages_skipped_existing: int = 0
    block_write_errors: int = 0
    swa_checkpoints_saved: int = 0
    swa_write_errors: int = 0
    decode_swa_checkpoints_saved: int = 0


# ---------------------------------------------------------------------------
# 有界重放 block 写保护工具（对应 prepare_tensor_input_v4.cpp:64-68）
# ---------------------------------------------------------------------------


def mask_replay_slot_mapping(
    slot_mapping: Any,
    positions: Any,
    cached_hit_tokens: int,
    *,
    start: int = 0,
    end: int | None = None,
) -> int:
    """将 `positions[i] < cached_hit_tokens` 对应的 `slot_mapping[i]` 置为 `-1`（跳过写回）。

    对应 `3rdparty/deepinfer/deepinfer/model_executor/layers/tilelang_ops/store_kv_cache.py:48`
    （`-1 denotes padding and is not stored`）与
    `3rdparty/deepinfer/csrc/engine/input_metadata/prepare_tensor_input_v4.cpp:64-68`。
    兼容 Python `list`、`array`、`numpy.ndarray` 与 `torch.Tensor`。
    """
    if cached_hit_tokens <= 0:
        return 0
    stop = len(slot_mapping) if end is None else end
    masked = 0
    for idx in range(start, stop):
        if int(positions[idx]) < cached_hit_tokens and int(slot_mapping[idx]) != -1:
            slot_mapping[idx] = -1
            masked += 1
    return masked


def mask_prompt_metadata_for_replay(
    prompt_inputs: Mapping[str, Any],
    seq_metadata_list: Sequence[Any],
    *,
    hit_tokens_by_request_id: Mapping[str, int] | None = None,
) -> int:
    """对 `prepare_prompt_v4` 产出的 `slot_mapping_store_ca` 施加有界重放写保护。

    遍历所有压缩倍率键（如 `"1"`、`"2"`），按 `cu_compressed_seqlens_q[ratio]` 定位每条序列在
    `positions_c[ratio]` / `slot_mapping_store_ca[ratio]` 的片段，把所有 `pos < cached_hit_tokens`
    的压缩 block 写槽置为 `-1`；不修改 `slot_mapping_store_swa`，确保重放段仍正常重建 SWA。
    """
    slot_ca_dict = prompt_inputs.get("slot_mapping_store_ca")
    pos_c_dict = prompt_inputs.get("positions_c")
    if not slot_ca_dict or not pos_c_dict:
        return 0
    cu_dict = prompt_inputs.get("cu_compressed_seqlens_q") or {}

    total_masked = 0
    for ratio_key, slot_mapping in slot_ca_dict.items():
        if slot_mapping is None:
            continue
        positions = pos_c_dict.get(ratio_key)
        if positions is None:
            continue
        cu = cu_dict.get(ratio_key)
        for seq_idx, seq_meta in enumerate(seq_metadata_list):
            req_id = getattr(seq_meta, "request_id", None)
            hit_tokens = 0
            if hit_tokens_by_request_id is not None and req_id in hit_tokens_by_request_id:
                hit_tokens = int(hit_tokens_by_request_id[req_id])
            else:
                hit_tokens = int(getattr(seq_meta, "cached_hit_tokens", 0))
            if hit_tokens <= 0:
                continue
            if cu is not None:
                seg_start = int(cu[seq_idx])
                seg_end = int(cu[seq_idx + 1])
            elif len(seq_metadata_list) == 1:
                seg_start = 0
                seg_end = len(slot_mapping)
            else:
                raise ValueError(
                    f"multi-sequence prompt_inputs missing cu_compressed_seqlens_q[{ratio_key!r}]"
                )
            total_masked += mask_replay_slot_mapping(
                slot_mapping, positions, hit_tokens, start=seg_start, end=seg_end
            )
    return total_masked


# ---------------------------------------------------------------------------
# DeepInferKvAdapter：核心读写薄适配层
# ---------------------------------------------------------------------------


def _default_block_table_getter(seq: Any) -> Sequence[int]:
    if hasattr(seq, "block_table"):
        return seq.block_table
    cache = getattr(seq, "cache", None)
    if cache is not None and hasattr(cache, "block_table"):
        return cache.block_table
    raise AttributeError(
        "Sequence has no `block_table` attribute; on upstream DeepInfer@68f0edbe "
        "expose `seq.cache.block_table` in pybind_sequence.cpp or pass `block_table_getter`."
    )


def _extract_token_ids(seq: Any) -> list[int]:
    data = getattr(seq, "data", None)
    if data is not None and hasattr(data, "get_token_ids"):
        return [int(t) for t in data.get_token_ids()]
    if hasattr(seq, "get_token_ids"):
        return [int(t) for t in seq.get_token_ids()]
    raise AttributeError("Sequence does not expose token IDs via `data.get_token_ids()`")


def _extract_prompt_len(seq: Any) -> int:
    if hasattr(seq, "get_prompt_len"):
        return int(seq.get_prompt_len())
    data = getattr(seq, "data", None)
    if data is not None and hasattr(data, "get_len"):
        return int(data.get_len())
    return len(_extract_token_ids(seq))


def _extract_seq_len(seq: Any) -> int:
    if hasattr(seq, "get_len"):
        return int(seq.get_len())
    return len(_extract_token_ids(seq))


def _is_aborted_or_failed(seq: Any) -> bool:
    status = getattr(seq, "status", None)
    name = getattr(status, "name", str(status))
    return name in _NON_CLEAN_FINISH_NAMES


def _is_finished(seq: Any) -> bool:
    fn = getattr(seq, "is_finished", None)
    if callable(fn):
        return bool(fn())
    status = getattr(seq, "status", None)
    name = getattr(status, "name", str(status))
    return name.startswith("FINISHED_")


class DeepInferKvAdapter:
    """DeepInfer 官方 `68f0edbe` 读写薄适配层。

    职责边界（`DESIGN.md` §1.2、§3、§4）：
    - 仅对接两个独立的 `StorageBackend`（`block_store` 与 `swa_store`）和两路独立
      `HostStagingPool`（隔离两路缓冲与在途请求）；
    - 不在存储层维护第二套前缀索引或调度器；
    - 写侧复用 `pe_prepare_save_kvcache` / `pe_do_save_kvcache` / `do_save_kvcache` /
      `copy_decode_states` 钩子边界；
    - 读侧在 `add_request(enqueue=False)` 与 `Scheduler.try_allocate_seq` / `add_sequence`
      之间完成查池、H2D 加载、有界重放计划或异常降级。
    """

    def __init__(
        self,
        *,
        config: AdapterConfig,
        block_store: StorageBackend,
        swa_store: StorageBackend,
        block_table_getter: Callable[[Any], Sequence[int]] | None = None,
        block_staging_pool: HostStagingPool | None = None,
        swa_staging_pool: HostStagingPool | None = None,
    ) -> None:
        if block_store is swa_store:
            raise ValueError("block_store and swa_store must be distinct StorageBackend instances")
        self.config = config
        self.block_store = block_store
        self.swa_store = swa_store
        self._get_block_table = block_table_getter or _default_block_table_getter
        self.keys = DeepInferKeyBuilder(
            schema_version=config.schema_version,
            scope=config.scope,
            model_revision=config.model_revision,
            block_layout=config.block_layout,
            swa_layout=config.swa_layout,
            extra_salt=config.extra_salt,
        )
        self.block_staging_pool = block_staging_pool or HostStagingPool(
            name="deepinfer-block-staging",
            buffer_bytes=config.block_layout.bytes_per_block,
            max_buffers=config.max_block_staging_buffers,
        )
        if swa_staging_pool is not None:
            self.swa_staging_pool: HostStagingPool | None = swa_staging_pool
        elif config.swa_layout.state_size_to_disk > 0:
            self.swa_staging_pool = HostStagingPool(
                name="deepinfer-swa-staging",
                buffer_bytes=config.swa_layout.state_size_to_disk,
                max_buffers=config.max_swa_staging_buffers,
            )
        else:
            self.swa_staging_pool = None

        self.metrics = AdapterMetrics()
        # 按 request_id 跟踪增量状态；请求完成后在 do_save_kvcache / release_request 中清理
        self._pending_prefill_plans: dict[str, PrefillSavePlan] = {}
        self._persisted_pages: dict[str, int] = {}
        self._persisted_swa_anchor: dict[str, int] = {}
        self._request_extra_digests: dict[str, str] = {}
        self._active_replays: dict[str, BoundedReplayPlan] = {}

    # ------------------------------------------------------------------
    # 生命周期收尾
    # ------------------------------------------------------------------

    def begin_shutdown(self) -> None:
        self.block_staging_pool.begin_shutdown()
        if self.swa_staging_pool is not None:
            self.swa_staging_pool.begin_shutdown()

    def close(self) -> tuple[int, int]:
        """关闭两路 staging pool，返回 `(block_in_use, swa_in_use)`。"""
        b_rem = self.block_staging_pool.close()
        s_rem = self.swa_staging_pool.close() if self.swa_staging_pool is not None else 0
        return b_rem, s_rem

    def release_request(self, request_id: str) -> None:
        """手动清理某请求的跟踪状态（如请求被 abort 或提前释放）。"""
        self._pending_prefill_plans.pop(request_id, None)
        self._persisted_pages.pop(request_id, None)
        self._persisted_swa_anchor.pop(request_id, None)
        self._request_extra_digests.pop(request_id, None)
        self._active_replays.pop(request_id, None)

    def get_active_replay_plan(self, request_id: str) -> BoundedReplayPlan | None:
        return self._active_replays.get(request_id)

    def apply_replay_write_mask(
        self,
        prompt_inputs: Mapping[str, Any],
        seq_metadata_list: Sequence[Any],
    ) -> int:
        """按当前活跃的 `BoundedReplayPlan` 屏蔽 `prepare_prompt_v4` 输出中的已命中 block 写槽。"""
        hit_map = {
            req_id: plan.hit_block_tokens for req_id, plan in self._active_replays.items()
        }
        return mask_prompt_metadata_for_replay(
            prompt_inputs,
            seq_metadata_list,
            hit_tokens_by_request_id=hit_map,
        )

    # ------------------------------------------------------------------
    # 读侧：add_request(enqueue=False) + Scheduler.try_allocate_seq 边界
    # ------------------------------------------------------------------

    def add_request_with_kv_cache(
        self,
        engine: Any,
        *,
        user_id: str,
        request_id: str,
        sampling_params: Any,
        prompt_token_ids: Any,
        multi_modal_data: dict[str, Any] | None = None,
        arrival_time: float | None = None,
        extra: dict[str, Any] | None = None,
        chunk_checkpoints: list[int] | None = None,
        extra_input_digest: str = "",
        gpu_blocks: Any | None = None,
        gpu_states: Any | None = None,
        h2d_event: RecordableEvent | None = None,
    ) -> tuple[Any | None, ReadResult | None]:
        """读侧入口：对齐 `LLMEngine.add_request(..., enqueue=False)`（`llm_engine.py:495-657`）。

        顺序：
        1. `seq = engine.add_request(..., enqueue=False)` 创建未入队的 `WAITING` 序列；
        2. 查 block 池并按需 `engine.scheduler.try_allocate_seq(seq)`（`block_manager.hpp:203`）
           预分配物理块与 state slot，经 host staging 加载并校验后 H2D；
        3. 查 SWA 池决定 `FULL_HIT` 或 `BOUNDED_REPLAY`；异常/缺 block 降级为 `FULL_RECOMPUTE`；
        4. `engine.scheduler.add_sequence(seq)`（`scheduler.hpp:146`）提交调度。
        """
        seq = engine.add_request(
            user_id=user_id,
            request_id=request_id,
            sampling_params=sampling_params,
            prompt_token_ids=prompt_token_ids,
            multi_modal_data=multi_modal_data,
            arrival_time=arrival_time,
            extra=extra,
            enqueue=False,
            chunk_checkpoints=chunk_checkpoints,
        )
        if seq is None:
            return None, None

        if _is_finished(seq):
            seq.schedulable = True
            engine.scheduler.add_sequence(seq)
            return seq, ReadResult(
                request_id=seq.request_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=_extract_prompt_len(seq),
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="sequence_already_finished",
            )

        blocks_ref = (
            gpu_blocks
            if gpu_blocks is not None
            else engine.driver_worker.cache_engine.gpu_blocks
        )
        states_ref = (
            gpu_states
            if gpu_states is not None
            else engine.driver_worker.cache_engine.gpu_states
        )
        result = self.load_for_sequence(
            seq,
            engine.scheduler,
            gpu_blocks=blocks_ref,
            gpu_states=states_ref,
            extra_input_digest=extra_input_digest,
            h2d_event=h2d_event,
        )
        engine.scheduler.add_sequence(seq)
        return seq, result

    def load_for_sequence(
        self,
        seq: Any,
        scheduler: Any,
        *,
        gpu_blocks: Any,
        gpu_states: Any,
        extra_input_digest: str = "",
        h2d_event: RecordableEvent | None = None,
    ) -> ReadResult:
        """对尚未入队的 `WAITING` 序列执行双池探测、预分配、加载与恢复模式决策。"""
        self.metrics.read_requests += 1
        req_id = str(seq.request_id)
        self._request_extra_digests[req_id] = extra_input_digest
        self._active_replays.pop(req_id, None)

        token_ids = _extract_token_ids(seq)
        prompt_len = _extract_prompt_len(seq)
        max_hit = compute_max_hit_tokens(
            prompt_len,
            reserved_tail_tokens=self.config.reserved_tail_tokens,
            lookahead_tokens=self.config.lookahead_tokens,
        )
        max_pages = max_hit // LOGICAL_TOKENS_PER_PAGE
        if max_pages <= 0:
            self.metrics.cold_misses += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
            )

        page_hashes = self.keys.compute_page_hashes(
            token_ids, max_pages, extra_input_digest=extra_input_digest
        )

        # 1. 探测最长连续、全 shard 就绪的 block 前缀（断链即停）
        try:
            probed_pages = self._probe_block_prefix(page_hashes)
        except Exception:
            self.metrics.block_read_errors += 1
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="block_probe_error",
            )

        # 无可用 block 前缀：即使 SWA 池有对象也绝不单独复用 SWA（且不发 SWA exists 避免续租）
        if probed_pages == 0:
            self.metrics.cold_misses += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
            )

        # 2. 在加载前通过 Scheduler.try_allocate_seq 原子预分配物理 block 与 state slot
        try:
            allocated = bool(scheduler.try_allocate_seq(seq))
        except Exception:
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="try_allocate_seq_error",
            )
        if not allocated:
            self.metrics.alloc_declined += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="try_allocate_seq_failed",
            )

        try:
            block_table = tuple(int(b) for b in self._get_block_table(seq))
            block_tables_by_shard = resolve_shard_tables(
                gpu_blocks, self.config.block_layout.shards
            )
            state_tables_by_shard = (
                resolve_shard_tables(gpu_states, self.config.swa_layout.shards)
                if self.config.swa_layout.state_size_to_disk > 0
                else {}
            )
        except Exception:
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="layout_table_error",
            )

        if len(block_table) < probed_pages:
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="block_table_too_short",
            )

        # 3. 逐页从 block 池拉入 host staging，整页全部 shard 就绪后 H2D scatter
        loaded_pages, block_err = self._load_block_pages(
            page_hashes=page_hashes[:probed_pages],
            block_table=block_table,
            block_tables_by_shard=block_tables_by_shard,
            h2d_event=h2d_event,
        )
        if block_err is not None:
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason=block_err,
            )

        block_hit_tokens = loaded_pages * LOGICAL_TOKENS_PER_PAGE
        if block_hit_tokens == 0:
            self.metrics.cold_misses += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="evicted_during_load",
            )

        # 记录已加载页数，后续写侧不会重复回写 [0, loaded_pages)
        self._persisted_pages[req_id] = loaded_pages

        # 4. 加载匹配锚点 `anchor = block_hit_tokens` 的 SWA checkpoint
        if self.config.swa_layout.state_size_to_disk == 0:
            seq.cached_hit_tokens = block_hit_tokens
            seq.num_cached_tokens = block_hit_tokens
            seq.swa_valid_start = 0
            self.metrics.full_hits += 1
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_HIT,
                prompt_len=prompt_len,
                block_hit_tokens=block_hit_tokens,
                num_cached_tokens=block_hit_tokens,
                cached_hit_tokens=block_hit_tokens,
                swa_valid_start=0,
                swa_anchor=None,
            )

        state_id = int(seq.state_id)
        if state_id < 0:
            self.metrics.read_degraded_errors += 1
            self._reset_sequence_cache_fields(seq)
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_RECOMPUTE,
                prompt_len=prompt_len,
                block_hit_tokens=0,
                num_cached_tokens=0,
                cached_hit_tokens=0,
                swa_valid_start=0,
                degraded_reason="missing_state_id",
            )

        swa_ok, swa_reason = self._load_swa_checkpoint(
            anchor_tokens=block_hit_tokens,
            anchor_page_hash=page_hashes[loaded_pages - 1],
            state_id=state_id,
            state_tables_by_shard=state_tables_by_shard,
            h2d_event=h2d_event,
        )
        if swa_ok:
            # 所有 shard 与 H2D event 齐备后才发布序列字段
            seq.cached_hit_tokens = block_hit_tokens
            seq.num_cached_tokens = block_hit_tokens
            seq.swa_valid_start = 0
            self._persisted_swa_anchor[req_id] = block_hit_tokens
            self.metrics.full_hits += 1
            self.metrics.swa_loaded += 1
            return ReadResult(
                request_id=req_id,
                mode=RecoveryMode.FULL_HIT,
                prompt_len=prompt_len,
                block_hit_tokens=block_hit_tokens,
                num_cached_tokens=block_hit_tokens,
                cached_hit_tokens=block_hit_tokens,
                swa_valid_start=0,
                swa_anchor=block_hit_tokens,
            )

        # 5. Block 命中但 SWA 不可用（miss 或 SWA 池异常）→ 官方 encoder bounded replay
        # 绝不发布残缺 SWA：清零 stored SWA 区，把起点回退到最后 128 hit tokens，保留所有已命中 block
        for shard_states in state_tables_by_shard.values():
            zero_swa_stored_region(
                shard_states, state_id, self.config.swa_layout, h2d_event=h2d_event
            )

        replay_start = block_hit_tokens - LOGICAL_TOKENS_PER_PAGE
        protected_logical = tuple(range(loaded_pages))
        protected_physical = block_table[:loaded_pages]
        replay_plan = BoundedReplayPlan(
            hit_block_tokens=block_hit_tokens,
            replay_start=replay_start,
            replay_tokens=LOGICAL_TOKENS_PER_PAGE,
            unhit_suffix_start=block_hit_tokens,
            unhit_suffix_tokens=prompt_len - block_hit_tokens,
            block_write_start=block_hit_tokens,
            protected_logical_pages=protected_logical,
            protected_physical_block_ids=protected_physical,
            replayed_logical_page=loaded_pages - 1,
            replayed_physical_block_id=block_table[loaded_pages - 1],
        )

        seq.cached_hit_tokens = block_hit_tokens
        seq.num_cached_tokens = replay_start
        seq.swa_valid_start = replay_start
        self._active_replays[req_id] = replay_plan
        self.metrics.bounded_replays += 1
        return ReadResult(
            request_id=req_id,
            mode=RecoveryMode.BOUNDED_REPLAY,
            prompt_len=prompt_len,
            block_hit_tokens=block_hit_tokens,
            num_cached_tokens=replay_start,
            cached_hit_tokens=block_hit_tokens,
            swa_valid_start=replay_start,
            swa_anchor=None,
            replay_plan=replay_plan,
            degraded_reason=swa_reason,
        )

    def _probe_block_prefix(self, page_hashes: Sequence[bytes]) -> int:
        probed = 0
        for page_idx, page_hash in enumerate(page_hashes):
            for shard in self.config.block_layout.shards:
                key = self.keys.block_key(page_idx, page_hash, shard)
                if not self.block_store.exists(key):
                    return probed
            probed += 1
        return probed

    def _load_block_pages(
        self,
        *,
        page_hashes: Sequence[bytes],
        block_table: tuple[int, ...],
        block_tables_by_shard: Mapping[str, Any],
        h2d_event: RecordableEvent | None,
    ) -> tuple[int, str | None]:
        """加载连续前缀页；每页所有 shard 均在 host staging 校验完整后再 H2D scatter。"""
        layout = self.config.block_layout
        nbytes = layout.bytes_per_block
        shards = layout.shards
        loaded_pages = 0

        for page_idx, page_hash in enumerate(page_hashes):
            block_id = block_table[page_idx]
            staged_bufs: list[tuple[str, Any]] = []
            try:
                page_missed = False
                for shard in shards:
                    try:
                        buf = self.block_staging_pool.acquire(nbytes)
                    except StagingPoolExhaustedError:
                        self.metrics.block_read_errors += 1
                        return 0, "block_staging_exhausted"
                    staged_bufs.append((shard, buf))
                    key = self.keys.block_key(page_idx, page_hash, shard)
                    view = buf.as_memoryview(nbytes)
                    try:
                        hit = self.block_store.get_into(key, view)
                    except TimeoutError:
                        # 超时无法确认 native I/O 已退出，隔离该 buffer 防止后续复用冲突
                        buf.release(quarantine=True)
                        staged_bufs.pop()
                        self.metrics.block_read_errors += 1
                        return 0, "block_read_timeout"
                    except Exception:
                        self.metrics.block_read_errors += 1
                        return 0, "block_read_error"
                    if not hit:
                        page_missed = True
                        break

                if page_missed:
                    # 探测与读取之间发生淘汰：截断到已完整加载的前缀页
                    self.metrics.block_evict_races += 1
                    break

                # 本页全部 shard 就绪且长度校验通过：H2D scatter 到已分配的物理页
                for shard, buf in staged_bufs:
                    scatter_block_page_from_staging(
                        buf.as_memoryview(nbytes),
                        block_tables_by_shard[shard],
                        block_id,
                        layout,
                        h2d_event=h2d_event,
                        allow_zero_block_id=self.config.allow_zero_block_id,
                    )
                loaded_pages += 1
                self.metrics.block_pages_loaded += 1
            finally:
                for _, buf in staged_bufs:
                    if buf.in_use:
                        buf.release(quarantine=False)

        return loaded_pages, None

    def _load_swa_checkpoint(
        self,
        *,
        anchor_tokens: int,
        anchor_page_hash: bytes,
        state_id: int,
        state_tables_by_shard: Mapping[str, Any],
        h2d_event: RecordableEvent | None,
    ) -> tuple[bool, str | None]:
        """从 SWA 池加载全部必需 shard 的 SWA 快照；全部成功后再 H2D 反序列化。"""
        layout = self.config.swa_layout
        expected_bytes = layout.state_size_to_disk
        if expected_bytes == 0:
            return True, None
        assert self.swa_staging_pool is not None

        staged_bufs: list[tuple[str, Any]] = []
        try:
            for shard in layout.shards:
                try:
                    buf = self.swa_staging_pool.acquire(expected_bytes)
                except StagingPoolExhaustedError:
                    self.metrics.swa_read_errors += 1
                    return False, "swa_staging_exhausted"
                staged_bufs.append((shard, buf))
                key = self.keys.swa_key(anchor_tokens, anchor_page_hash, shard)
                view = buf.as_memoryview(expected_bytes)
                try:
                    hit = self.swa_store.get_into(key, view)
                except TimeoutError:
                    buf.release(quarantine=True)
                    staged_bufs.pop()
                    self.metrics.swa_read_errors += 1
                    return False, "swa_read_timeout"
                except Exception:
                    self.metrics.swa_read_errors += 1
                    return False, "swa_read_error"
                if not hit:
                    self.metrics.swa_misses += 1
                    return False, "swa_miss"

            for shard, buf in staged_bufs:
                deserialize_swa_state_from_staging(
                    buf.as_memoryview(expected_bytes),
                    state_tables_by_shard[shard],
                    state_id,
                    anchor_tokens,
                    layout,
                    h2d_event=h2d_event,
                )
            return True, None
        finally:
            for _, buf in staged_bufs:
                if buf.in_use:
                    buf.release(quarantine=False)

    @staticmethod
    def _reset_sequence_cache_fields(seq: Any) -> None:
        seq.cached_hit_tokens = 0
        seq.num_cached_tokens = 0
        seq.swa_valid_start = 0

    # ------------------------------------------------------------------
    # 写侧：pe_prepare_save_kvcache / pe_do_save_kvcache / do_save_kvcache
    # ------------------------------------------------------------------

    def pe_prepare_save_kvcache(
        self,
        scheduled: Sequence[Any],
        finished: Sequence[Any],
    ) -> dict[str, PrefillSavePlan]:
        """对齐 `LLMEngine.pe_prepare_save_kvcache`（`llm_engine.py:847,868`）。

        在 `pre_sampler_sync`（prefill 步）调用：
        - 捕获本轮已计算覆盖的完整 128-token 页（跳过已命中和已保存页）；
        - 仅在最后一个 prefill chunk（`chunked_rest_len == 0` 且覆盖到 `prompt_len`）按
          `C = ((L - 1) // 128) * 128` 规划 SWA checkpoint（`C < 128` 或中间 chunk 为 `None`）；
        - 快照 `block_table` 与 `state_id`，供 `post_process` 阶段的 `pe_do_save_kvcache` 消费。
        """
        plans: dict[str, PrefillSavePlan] = {}
        for seq in scheduled:
            if _is_aborted_or_failed(seq):
                continue
            plan = self._build_prefill_save_plan(seq)
            self._pending_prefill_plans[plan.request_id] = plan
            plans[plan.request_id] = plan

        for seq in finished:
            if _is_aborted_or_failed(seq):
                self.release_request(str(seq.request_id))
        return plans

    def _build_prefill_save_plan(self, seq: Any) -> PrefillSavePlan:
        req_id = str(seq.request_id)
        token_ids = _extract_token_ids(seq)
        prompt_len = _extract_prompt_len(seq)
        chunked_rest_len = int(getattr(seq, "chunked_rest_len", 0))
        num_cached = int(getattr(seq, "num_cached_tokens", 0))
        inflight = int(getattr(seq, "total_inflight_tokens", 0))
        effective_pos = min(prompt_len, max(num_cached + inflight, prompt_len - chunked_rest_len))
        is_last_chunk = chunked_rest_len == 0 and effective_pos >= prompt_len

        completed_pages = effective_pos // LOGICAL_TOKENS_PER_PAGE
        already_saved = max(
            self._persisted_pages.get(req_id, 0),
            int(getattr(seq, "cached_hit_tokens", 0)) // LOGICAL_TOKENS_PER_PAGE,
        )
        pages_to_save = tuple(range(already_saved, completed_pages))

        swa_anchor = compute_prefill_swa_checkpoint(prompt_len) if is_last_chunk else None
        extra_digest = self._request_extra_digests.get(req_id, "")
        needed_pages = max(
            completed_pages,
            (swa_anchor // LOGICAL_TOKENS_PER_PAGE) if swa_anchor is not None else 0,
        )
        page_hashes = tuple(
            self.keys.compute_page_hashes(
                token_ids[:prompt_len], needed_pages, extra_input_digest=extra_digest
            )
        )
        block_table = tuple(int(b) for b in self._get_block_table(seq))
        state_id = int(getattr(seq, "state_id", -1))

        return PrefillSavePlan(
            request_id=req_id,
            prompt_len=prompt_len,
            effective_pos=effective_pos,
            is_last_chunk=is_last_chunk,
            pages_to_save=pages_to_save,
            block_table_snapshot=block_table,
            state_id=state_id,
            swa_anchor=swa_anchor,
            page_hashes=page_hashes,
            extra_input_digest=extra_digest,
        )

    def pe_do_save_kvcache(
        self,
        scheduled: Sequence[Any],
        finished: Sequence[Any],
        *,
        gpu_blocks: Any,
        gpu_states: Any,
        compute_event: SyncEvent | None = None,
    ) -> WriteSummary:
        """对齐 `LLMEngine.pe_do_save_kvcache`（`llm_engine.py:850,1008`）。

        在 `post_process`（前向与采样同步完成后、`_process_model_outputs` 前）调用：
        - 按 page 将新完成的 block KV 经 host staging 写入 `block_store`；
        - 仅在最后一个 prefill chunk 且 `C = ((L - 1) // 128) * 128 >= 128` 时，将
          `gpu_states[state_id]` 的 stored SWA 区按 ring 语义序列化写入 `swa_store`；
        - 写失败按错误计数并吞掉异常，不阻断推理主路径（`DESIGN.md` §5）。
        """
        block_tables_by_shard = resolve_shard_tables(gpu_blocks, self.config.block_layout.shards)
        state_tables_by_shard = (
            resolve_shard_tables(gpu_states, self.config.swa_layout.shards)
            if self.config.swa_layout.state_size_to_disk > 0
            else {}
        )

        saved_blocks = 0
        skipped_blocks = 0
        block_errors = 0
        saved_swa = 0
        swa_errors = 0
        saved_swa_anchors: dict[str, int] = {}

        for seq in scheduled:
            req_id = str(seq.request_id)
            if _is_aborted_or_failed(seq):
                self._pending_prefill_plans.pop(req_id, None)
                continue

            plan = self._pending_prefill_plans.pop(req_id, None)
            if plan is None:
                plan = self._build_prefill_save_plan(seq)

            b_saved, b_skipped, b_err = self._save_block_pages(
                req_id=req_id,
                pages_to_save=plan.pages_to_save,
                page_hashes=plan.page_hashes,
                block_table=plan.block_table_snapshot,
                block_tables_by_shard=block_tables_by_shard,
                compute_event=compute_event,
            )
            saved_blocks += b_saved
            skipped_blocks += b_skipped
            block_errors += b_err

            if (
                plan.is_last_chunk
                and plan.swa_anchor is not None
                and plan.state_id >= 0
                and self.config.swa_layout.state_size_to_disk > 0
                and plan.swa_anchor > self._persisted_swa_anchor.get(req_id, 0)
            ):
                anchor_page_idx = (plan.swa_anchor // LOGICAL_TOKENS_PER_PAGE) - 1
                ok = self._save_swa_checkpoint(
                    anchor_tokens=plan.swa_anchor,
                    anchor_page_hash=plan.page_hashes[anchor_page_idx],
                    state_id=plan.state_id,
                    state_tables_by_shard=state_tables_by_shard,
                    compute_event=compute_event,
                )
                if ok:
                    saved_swa += 1
                    self.metrics.swa_checkpoints_saved += 1
                    self._persisted_swa_anchor[req_id] = plan.swa_anchor
                    saved_swa_anchors[req_id] = plan.swa_anchor
                else:
                    swa_errors += 1

            if plan.is_last_chunk:
                self._active_replays.pop(req_id, None)

        for seq in finished:
            self.release_request(str(seq.request_id))

        return WriteSummary(
            block_pages_saved=saved_blocks,
            block_pages_skipped=skipped_blocks,
            block_errors=block_errors,
            swa_checkpoints_saved=saved_swa,
            swa_errors=swa_errors,
            saved_swa_anchors=saved_swa_anchors,
        )

    def copy_decode_states(
        self,
        scheduler_outputs: Any,
        engine: Any,
    ) -> bool:
        """对齐 `LLMEngine.copy_decode_states`（`llm_engine.py:840-842,955-956`）。

        当 decode 序列跨过新的 128-token 边界时，触发 `engine.do_copy_state(to_copy)` 将当前
        `gpu_states[state_id]` 快照到 `engine.copy_state[state_id]` 并更新 `last_copy_state_token_idx`。
        """
        if not self.config.save_on_decode or getattr(engine, "copy_state", None) is None:
            return False
        if getattr(scheduler_outputs, "prompt_run", False):
            return False

        to_copy: list[Any] = []
        for seq in getattr(scheduler_outputs, "scheduled_seqs", ()):
            if _is_aborted_or_failed(seq) or int(getattr(seq, "state_id", -1)) < 0:
                continue
            cur_grain = int(getattr(seq, "num_cached_tokens", 0)) // LOGICAL_TOKENS_PER_PAGE
            last_grain = (
                int(getattr(seq, "last_copy_state_token_idx", 0)) // LOGICAL_TOKENS_PER_PAGE
            )
            if cur_grain > last_grain and cur_grain >= 1:
                to_copy.append(seq)

        if not to_copy:
            return False
        engine.do_copy_state(to_copy)
        return True

    def do_save_kvcache(
        self,
        scheduled: Sequence[Any],
        finished: Sequence[Any],
        *,
        gpu_blocks: Any,
        copy_states: Any | None = None,
        compute_event: SyncEvent | None = None,
    ) -> WriteSummary:
        """对齐 `LLMEngine.do_save_kvcache`（`llm_engine.py:844,865-866`）。

        在 decode 步 `pre_sampler_sync`（`copy_state_event.synchronize()` 之后）调用：
        - 按 page 保存 decode 期间新跨过 128-token 边界的 block KV；
        - 对正常结束的 `finished` 序列，仅使用已完成同步的 `copy_states` 副本与对齐锚点
          `anchor = (seq.last_copy_state_token_idx // 128) * 128` 落盘 SWA，绝不把当前活跃
          `gpu_states` ring 尾指针直接当 checkpoint（`DESIGN.md` §1.2）。
        """
        if not self.config.save_on_decode:
            for seq in finished:
                self.release_request(str(seq.request_id))
            return WriteSummary()

        block_tables_by_shard = resolve_shard_tables(gpu_blocks, self.config.block_layout.shards)
        copy_tables_by_shard = (
            resolve_shard_tables(copy_states, self.config.swa_layout.shards)
            if copy_states is not None and self.config.swa_layout.state_size_to_disk > 0
            else None
        )

        saved_blocks = 0
        skipped_blocks = 0
        block_errors = 0
        saved_swa = 0
        swa_errors = 0
        saved_swa_anchors: dict[str, int] = {}

        # 去重收集本步涉及的序列，先补存所有新完成的完整 128-token block 页
        seen_ids: set[str] = set()
        candidates: list[Any] = []
        for seq in (*scheduled, *finished):
            req_id = str(seq.request_id)
            if req_id not in seen_ids:
                seen_ids.add(req_id)
                candidates.append(seq)

        for seq in candidates:
            if _is_aborted_or_failed(seq):
                continue
            req_id = str(seq.request_id)
            token_ids = _extract_token_ids(seq)
            valid_len = min(int(getattr(seq, "num_cached_tokens", 0)), _extract_seq_len(seq))
            completed_pages = valid_len // LOGICAL_TOKENS_PER_PAGE
            already_saved = max(
                self._persisted_pages.get(req_id, 0),
                int(getattr(seq, "cached_hit_tokens", 0)) // LOGICAL_TOKENS_PER_PAGE,
            )
            if completed_pages > already_saved:
                extra_digest = self._request_extra_digests.get(req_id, "")
                page_hashes = self.keys.compute_page_hashes(
                    token_ids, completed_pages, extra_input_digest=extra_digest
                )
                block_table = tuple(int(b) for b in self._get_block_table(seq))
                b_saved, b_skipped, b_err = self._save_block_pages(
                    req_id=req_id,
                    pages_to_save=tuple(range(already_saved, completed_pages)),
                    page_hashes=page_hashes,
                    block_table=block_table,
                    block_tables_by_shard=block_tables_by_shard,
                    compute_event=compute_event,
                )
                saved_blocks += b_saved
                skipped_blocks += b_skipped
                block_errors += b_err

        # 仅在请求正常结束且存在已同步 copy_state 副本时，按对齐锚点保存 decode SWA
        for seq in finished:
            req_id = str(seq.request_id)
            try:
                if _is_aborted_or_failed(seq) or copy_tables_by_shard is None:
                    continue
                state_id = int(getattr(seq, "state_id", -1))
                if state_id < 0:
                    continue
                last_copy_idx = int(getattr(seq, "last_copy_state_token_idx", 0))
                anchor = compute_decode_swa_checkpoint(last_copy_idx)
                if anchor is None:
                    continue
                prev_anchor = self._persisted_swa_anchor.get(req_id, 0)
                if anchor <= prev_anchor:
                    continue
                token_ids = _extract_token_ids(seq)
                if len(token_ids) < anchor:
                    continue
                extra_digest = self._request_extra_digests.get(req_id, "")
                anchor_pages = anchor // LOGICAL_TOKENS_PER_PAGE
                page_hashes = self.keys.compute_page_hashes(
                    token_ids, anchor_pages, extra_input_digest=extra_digest
                )
                ok = self._save_swa_checkpoint(
                    anchor_tokens=anchor,
                    anchor_page_hash=page_hashes[anchor_pages - 1],
                    state_id=state_id,
                    state_tables_by_shard=copy_tables_by_shard,
                    compute_event=compute_event,
                )
                if ok:
                    saved_swa += 1
                    self.metrics.swa_checkpoints_saved += 1
                    self.metrics.decode_swa_checkpoints_saved += 1
                    saved_swa_anchors[req_id] = anchor
                else:
                    swa_errors += 1
            finally:
                self.release_request(req_id)

        return WriteSummary(
            block_pages_saved=saved_blocks,
            block_pages_skipped=skipped_blocks,
            block_errors=block_errors,
            swa_checkpoints_saved=saved_swa,
            swa_errors=swa_errors,
            saved_swa_anchors=saved_swa_anchors,
        )

    def _save_block_pages(
        self,
        *,
        req_id: str,
        pages_to_save: Sequence[int],
        page_hashes: Sequence[bytes],
        block_table: tuple[int, ...],
        block_tables_by_shard: Mapping[str, Any],
        compute_event: SyncEvent | None,
    ) -> tuple[int, int, int]:
        layout = self.config.block_layout
        nbytes = layout.bytes_per_block
        saved = 0
        skipped = 0
        errors = 0

        for page_idx in pages_to_save:
            if page_idx >= len(block_table) or page_idx >= len(page_hashes):
                errors += 1
                self.metrics.block_write_errors += 1
                continue
            block_id = block_table[page_idx]
            page_hash = page_hashes[page_idx]
            page_all_ok = True
            page_wrote_any = False

            for shard in layout.shards:
                key = self.keys.block_key(page_idx, page_hash, shard)
                if self.config.skip_existing_on_save:
                    try:
                        if self.block_store.exists(key):
                            continue
                    except Exception:
                        # exists 失败不视为存在，降级继续尝试写入
                        pass

                buf = None
                try:
                    buf = self.block_staging_pool.acquire(nbytes)
                    view = gather_block_page_to_staging(
                        block_tables_by_shard[shard],
                        block_id,
                        layout,
                        buf.as_memoryview(nbytes),
                        compute_event=compute_event,
                        allow_zero_block_id=self.config.allow_zero_block_id,
                    )
                    self.block_store.put(key, view)
                    page_wrote_any = True
                except TimeoutError:
                    if buf is not None and buf.in_use:
                        buf.release(quarantine=True)
                        buf = None
                    page_all_ok = False
                    errors += 1
                    self.metrics.block_write_errors += 1
                except Exception:
                    page_all_ok = False
                    errors += 1
                    self.metrics.block_write_errors += 1
                finally:
                    if buf is not None and buf.in_use:
                        buf.release(quarantine=False)

            if page_all_ok:
                if page_wrote_any:
                    saved += 1
                    self.metrics.block_pages_saved += 1
                else:
                    skipped += 1
                    self.metrics.block_pages_skipped_existing += 1
                if self._persisted_pages.get(req_id, 0) == page_idx:
                    self._persisted_pages[req_id] = page_idx + 1

        return saved, skipped, errors

    def _save_swa_checkpoint(
        self,
        *,
        anchor_tokens: int,
        anchor_page_hash: bytes,
        state_id: int,
        state_tables_by_shard: Mapping[str, Any],
        compute_event: SyncEvent | None,
    ) -> bool:
        layout = self.config.swa_layout
        out_bytes = layout.state_size_to_disk
        if out_bytes == 0:
            return True
        assert self.swa_staging_pool is not None

        all_ok = True
        for shard in layout.shards:
            key = self.keys.swa_key(anchor_tokens, anchor_page_hash, shard)
            buf = None
            try:
                buf = self.swa_staging_pool.acquire(out_bytes)
                view = serialize_swa_state_to_staging(
                    state_tables_by_shard[shard],
                    state_id,
                    anchor_tokens,
                    layout,
                    buf.as_memoryview(out_bytes),
                    compute_event=compute_event,
                )
                self.swa_store.put(key, view)
            except TimeoutError:
                if buf is not None and buf.in_use:
                    buf.release(quarantine=True)
                    buf = None
                all_ok = False
                self.metrics.swa_write_errors += 1
            except Exception:
                all_ok = False
                self.metrics.swa_write_errors += 1
            finally:
                if buf is not None and buf.in_use:
                    buf.release(quarantine=False)
        return all_ok


def attach_to_llm_engine(
    engine: Any,
    adapter: DeepInferKvAdapter,
    *,
    gpu_blocks_getter: Callable[[], Any] | None = None,
    gpu_states_getter: Callable[[], Any] | None = None,
    copy_states_getter: Callable[[], Any | None] | None = None,
) -> DeepInferKvAdapter:
    """将写侧虚函数 hook 绑定到 DeepInfer `LLMEngine` 实例（无需 fork 官方源码）。

    绑定目标（`3rdparty/deepinfer/deepinfer/engine/llm_engine.py:840-852`）：
    - `engine.copy_decode_states`
    - `engine.pe_prepare_save_kvcache`
    - `engine.pe_do_save_kvcache`
    - `engine.do_save_kvcache`
    """
    get_blocks = gpu_blocks_getter or (lambda: engine.driver_worker.cache_engine.gpu_blocks)
    get_states = gpu_states_getter or (lambda: engine.driver_worker.cache_engine.gpu_states)
    get_copy_states = copy_states_getter or (lambda: getattr(engine, "copy_state", None))

    def _copy_decode_states(scheduler_outputs: Any) -> bool:
        return adapter.copy_decode_states(scheduler_outputs, engine)

    def _pe_prepare_save_kvcache(scheduled: Sequence[Any], finished: Sequence[Any]) -> None:
        adapter.pe_prepare_save_kvcache(scheduled, finished)

    def _pe_do_save_kvcache(scheduled: Sequence[Any], finished: Sequence[Any]) -> None:
        adapter.pe_do_save_kvcache(
            scheduled,
            finished,
            gpu_blocks=get_blocks(),
            gpu_states=get_states(),
        )

    def _do_save_kvcache(scheduled: Sequence[Any], finished: Sequence[Any]) -> None:
        adapter.do_save_kvcache(
            scheduled,
            finished,
            gpu_blocks=get_blocks(),
            copy_states=get_copy_states(),
        )

    engine.copy_decode_states = _copy_decode_states
    engine.pe_prepare_save_kvcache = _pe_prepare_save_kvcache
    engine.pe_do_save_kvcache = _pe_do_save_kvcache
    engine.do_save_kvcache = _do_save_kvcache
    return adapter
