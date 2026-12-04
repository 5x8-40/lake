"""DeepInfer v1 host staging 缓冲管理与原生 paged / SWA StateBlock 序列化。

设计对齐 `DESIGN.md` §1.2、§3、§4 与 `3rdparty/deepinfer@68f0edbe`：
- Block KV：每页对应 128 个逻辑 token（`cache_engine.py:34` `KVSTORE_GRAIN`），
  按引擎在 `CacheEngine.allocate_gpu_cache`（`cache_engine.py:884-900`）分配的
  原生 `[num_blocks, bytes_per_block]` uint8 字节行原样存取，不做统一格式转换。
- SWA KV：对齐 `StateBlock`（`cache_engine.py:160-246`）的分区布局
  `[stored SWA | dropped YOCO consumer SWA | compression state]`，仅落盘/恢复
  前部 stored SWA 的 inference 窗口（`state_size_to_disk` 字节），不触碰 dropped 区。
  开启 extra-state 时执行与 `state_cache.py:37-45` (`select_state_slice_ref`) /
  `state_cache.py:73-81` (`load_state_to_cache_ref`) 完全一致的 ring 重排。
- 缓冲兼容：同时支持 `bytearray`/`memoryview`、自定义 mock tensor、可选 `numpy.ndarray`
  与可选 `torch.Tensor`（含 CPU / CUDA / NPU），无 `torch`/`torch_npu`/`numpy` 的
  纯 CPU CI 环境可完整运行。
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

LOGICAL_TOKENS_PER_PAGE = 128
LAYER_ALIGNMENT_BYTES = 32


def align_up(value: int, alignment: int) -> int:
    """向上对齐到 alignment 的倍数（对应 `cache_engine.py:38` `_align_to_multiple`）。"""
    if alignment <= 0:
        raise ValueError(f"alignment must be positive, got {alignment}")
    if value < 0:
        raise ValueError(f"value must be non-negative, got {value}")
    return ((value + alignment - 1) // alignment) * alignment


def _validate_non_empty_str(name: str, value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty, trimmed string")


def _validate_shards(shards: tuple[str, ...]) -> None:
    if not shards:
        raise ValueError("shards must not be empty")
    seen: set[str] = set()
    for shard in shards:
        _validate_non_empty_str("shard", shard)
        if shard in seen:
            raise ValueError(f"duplicate shard id: {shard!r}")
        seen.add(shard)


def _is_positive_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _is_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


# ---------------------------------------------------------------------------
# 布局描述符（Block Page & SWA StateBlock）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlockPageLayout:
    """单个 shard 上一个原生 KV block 页的字节布局。

    对应 `3rdparty/deepinfer@68f0edbe`:
    - `cache_engine.py:34` `KVSTORE_GRAIN = 128`
    - `cache_engine.py:424-437` `KVCacheManager.finalize`
    - `cache_engine.py:844-847` `CacheEngine.get_kvcache_layout`
    - `cache_engine.py:884-900` `CacheEngine.allocate_gpu_cache`
    """

    layout_id: str
    bytes_per_block: int
    tokens_per_page: int = LOGICAL_TOKENS_PER_PAGE
    shards: tuple[str, ...] = ("s0",)
    layer_slices: tuple[tuple[int, int, int], ...] = ()

    def __post_init__(self) -> None:
        _validate_non_empty_str("layout_id", self.layout_id)
        if not _is_positive_int(self.bytes_per_block):
            raise ValueError("bytes_per_block must be a positive integer")
        if self.tokens_per_page != LOGICAL_TOKENS_PER_PAGE:
            raise ValueError(
                f"DeepInfer v1 requires tokens_per_page={LOGICAL_TOKENS_PER_PAGE}, "
                f"got {self.tokens_per_page}"
            )
        _validate_shards(self.shards)
        for layer_id, offset, length in self.layer_slices:
            if not _is_non_negative_int(layer_id):
                raise ValueError(f"invalid layer_id: {layer_id!r}")
            if not _is_non_negative_int(offset) or offset % LAYER_ALIGNMENT_BYTES != 0:
                raise ValueError(
                    f"layer {layer_id} kv_offset must be 32B-aligned, got {offset}"
                )
            if not _is_positive_int(length):
                raise ValueError(f"layer {layer_id} kv_length must be positive, got {length}")
            if offset + length > self.bytes_per_block:
                raise ValueError(
                    f"layer {layer_id} slice [{offset}, {offset + length}) exceeds "
                    f"bytes_per_block={self.bytes_per_block}"
                )


@dataclass(frozen=True)
class SwaStateLayout:
    """SWA `StateBlock` 与 ring 布局描述。

    精确镜像 `3rdparty/deepinfer@68f0edbe`:
    - `cache_engine.py:160-246` `StateBlock`
    - `cache_engine.py:485-520` `GPUCacheInterface` 类字段
    - `cache_engine.py:654-794` `_carve_state_views` / `select_state_slice_to_store` /
      `load_state_from_store_to_prefill_cache`
    """

    layout_id: str
    swa_store_num_layer: int
    swa_block_size_inference: int
    swa_block_size_kvstore: int
    swa_bytes_per_token: int
    swa_drop_num_layer: int = 0
    compress_total_bytes_kvstore: int = 0
    layer_alignment: int = LAYER_ALIGNMENT_BYTES
    shards: tuple[str, ...] = ("s0",)

    def __post_init__(self) -> None:
        _validate_non_empty_str("layout_id", self.layout_id)
        if not _is_non_negative_int(self.swa_store_num_layer):
            raise ValueError("swa_store_num_layer must be a non-negative integer")
        if not _is_non_negative_int(self.swa_drop_num_layer):
            raise ValueError("swa_drop_num_layer must be a non-negative integer")
        if not _is_non_negative_int(self.compress_total_bytes_kvstore):
            raise ValueError("compress_total_bytes_kvstore must be a non-negative integer")
        if not _is_positive_int(self.layer_alignment):
            raise ValueError("layer_alignment must be a positive integer")
        _validate_shards(self.shards)

        if self.swa_num_layer > 0:
            if not _is_positive_int(self.swa_block_size_inference):
                raise ValueError("swa_block_size_inference must be positive when SWA layers exist")
            if not _is_positive_int(self.swa_block_size_kvstore):
                raise ValueError("swa_block_size_kvstore must be positive when SWA layers exist")
            if self.swa_block_size_kvstore < self.swa_block_size_inference:
                raise ValueError(
                    "swa_block_size_kvstore must be >= swa_block_size_inference "
                    f"({self.swa_block_size_kvstore} < {self.swa_block_size_inference})"
                )
            if not _is_positive_int(self.swa_bytes_per_token):
                raise ValueError("swa_bytes_per_token must be positive when SWA layers exist")

    @property
    def swa_num_layer(self) -> int:
        return self.swa_store_num_layer + self.swa_drop_num_layer

    @property
    def uses_extra_state_ring(self) -> bool:
        return self.swa_block_size_kvstore > self.swa_block_size_inference

    @property
    def swa_bytes_per_layer_kvstore(self) -> int:
        return self.swa_block_size_kvstore * self.swa_bytes_per_token

    @property
    def swa_bytes_per_layer_kvstore_pad(self) -> int:
        return align_up(self.swa_bytes_per_layer_kvstore, self.layer_alignment)

    @property
    def swa_bytes_per_layer_inference(self) -> int:
        return self.swa_block_size_inference * self.swa_bytes_per_token

    @property
    def swa_bytes_per_layer_inference_pad(self) -> int:
        return align_up(self.swa_bytes_per_layer_inference, self.layer_alignment)

    @property
    def swa_store_total_bytes_kvstore_pad(self) -> int:
        return self.swa_store_num_layer * self.swa_bytes_per_layer_kvstore_pad

    @property
    def swa_store_total_bytes_inference_pad(self) -> int:
        return self.swa_store_num_layer * self.swa_bytes_per_layer_inference_pad

    @property
    def swa_drop_total_bytes_kvstore_pad(self) -> int:
        return self.swa_drop_num_layer * self.swa_bytes_per_layer_kvstore_pad

    @property
    def swa_total_bytes_kvstore_pad(self) -> int:
        return self.swa_num_layer * self.swa_bytes_per_layer_kvstore_pad

    @property
    def state_size_to_disk(self) -> int:
        """落盘/入池对象字节数（对应 `StateBlock.state_size_to_disk`, `cache_engine.py:246`）。"""
        return self.swa_store_total_bytes_inference_pad

    @property
    def total_bytes_kvstore(self) -> int:
        """`gpu_states` 单行字节数（对应 `StateBlock.total_bytes_kvstore`, `cache_engine.py:241-244`）。"""
        raw = self.swa_total_bytes_kvstore_pad + self.compress_total_bytes_kvstore
        if self.swa_num_layer > 0:
            slot_align = math.lcm(self.layer_alignment, self.swa_bytes_per_token)
            return align_up(raw, slot_align)
        return align_up(raw, self.layer_alignment)

    @classmethod
    def from_gpu_cache_interface(
        cls,
        layout_id: str,
        iface: Any,
        *,
        shards: tuple[str, ...] = ("s0",),
        layer_alignment: int = LAYER_ALIGNMENT_BYTES,
    ) -> SwaStateLayout:
        """从 DeepInfer `GPUCacheInterface` 类字段构建布局（Phase 2 真机接线用）。"""
        if not getattr(iface, "cache_info_ready", False):
            raise ValueError("GPUCacheInterface.cache_info_ready is False")
        block_size_inf = int(iface.swa_block_size_inference)
        bytes_per_layer_inf = int(iface.swa_bytes_per_layer_inference)
        bytes_per_token = bytes_per_layer_inf // block_size_inf if block_size_inf > 0 else 0
        compress_bytes = max(
            0,
            int(iface.dropped_bytes_inference) - int(iface.swa_drop_total_bytes_inference_pad),
        )
        return cls(
            layout_id=layout_id,
            swa_store_num_layer=int(iface.swa_store_num_layer),
            swa_drop_num_layer=int(iface.swa_drop_num_layer),
            swa_block_size_inference=block_size_inf,
            swa_block_size_kvstore=int(iface.swa_block_size_kvstore),
            swa_bytes_per_token=bytes_per_token,
            compress_total_bytes_kvstore=compress_bytes,
            layer_alignment=layer_alignment,
            shards=shards,
        )


# ---------------------------------------------------------------------------
# Host Staging Buffer Pool（有界、可复用、超时隔离）
# ---------------------------------------------------------------------------


class StagingPoolExhaustedError(RuntimeError):
    """Host staging 缓冲池已达上限，无法立即分配。"""


class StagingBuffer:
    """单块连续 host staging buffer。

    生命周期约束（`DESIGN.md` §4）：
    - `in_use` 期间由单次 D2H/H2D/Store I/O 独占；
    - 调用方完成或确认 I/O 已 drain 后调用 `release()` 归还；
    - 若 native I/O 超时且无法确认已退出，须以 `quarantine=True` 释放，
      从空闲池永久隔离，防止后续复用发生 use-after-free。
    """

    __slots__ = ("buffer_id", "capacity", "_raw", "_pool", "_in_use", "_quarantined")

    def __init__(
        self,
        buffer_id: int,
        raw: bytearray | memoryview,
        pool: HostStagingPool,
    ) -> None:
        view = memoryview(raw)
        if view.ndim != 1 or view.format != "B" or not view.c_contiguous or view.readonly:
            raise TypeError("staging backing buffer must be a writable 1D contiguous byte buffer")
        self.buffer_id = buffer_id
        self.capacity = len(view)
        self._raw = raw
        self._pool = pool
        self._in_use = True
        self._quarantined = False

    @property
    def in_use(self) -> bool:
        return self._in_use

    @property
    def quarantined(self) -> bool:
        return self._quarantined

    def as_memoryview(self, nbytes: int | None = None) -> memoryview:
        if not self._in_use or self._quarantined:
            raise RuntimeError(f"staging buffer {self.buffer_id} is not active")
        size = self.capacity if nbytes is None else nbytes
        if size < 0 or size > self.capacity:
            raise ValueError(f"requested {size} bytes exceeds capacity {self.capacity}")
        return memoryview(self._raw)[:size]

    def release(self, *, quarantine: bool = False) -> None:
        self._pool.release(self, quarantine=quarantine)

    def __enter__(self) -> StagingBuffer:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._in_use:
            self.release(quarantine=False)


@dataclass(frozen=True)
class StagingPoolStats:
    name: str
    buffer_bytes: int
    max_buffers: int
    allocated: int
    in_use: int
    available: int
    quarantined: int
    peak_in_use: int
    acquire_count: int
    exhausted_count: int
    closed: bool


class HostStagingPool:
    """有界、可复用的 host staging 缓冲池（block 与 SWA 两路各自独立建池）。"""

    def __init__(
        self,
        *,
        name: str,
        buffer_bytes: int,
        max_buffers: int,
        allocator: Callable[[int], bytearray | memoryview] | None = None,
    ) -> None:
        _validate_non_empty_str("name", name)
        if not _is_positive_int(buffer_bytes):
            raise ValueError("buffer_bytes must be a positive integer")
        if not _is_positive_int(max_buffers):
            raise ValueError("max_buffers must be a positive integer")
        self.name = name
        self.buffer_bytes = buffer_bytes
        self.max_buffers = max_buffers
        self._allocator = allocator or (lambda n: bytearray(n))
        self._lock = threading.Lock()
        self._free: list[StagingBuffer] = []
        self._allocated = 0
        self._in_use = 0
        self._quarantined = 0
        self._peak_in_use = 0
        self._acquire_count = 0
        self._exhausted_count = 0
        self._next_id = 0
        self._closing = False
        self._closed = False

    def acquire(self, min_bytes: int | None = None) -> StagingBuffer:
        if min_bytes is not None:
            if not _is_non_negative_int(min_bytes):
                raise ValueError(f"min_bytes must be non-negative, got {min_bytes}")
            if min_bytes > self.buffer_bytes:
                raise ValueError(
                    f"staging pool {self.name!r} buffer_bytes={self.buffer_bytes} "
                    f"is smaller than requested {min_bytes}"
                )
        with self._lock:
            if self._closing or self._closed:
                raise RuntimeError(f"staging pool {self.name!r} is closing/closed")
            if self._free:
                buf = self._free.pop()
                buf._in_use = True
            elif self._allocated < self.max_buffers:
                buf_id = self._next_id
                self._next_id += 1
                raw = self._allocator(self.buffer_bytes)
                buf = StagingBuffer(buf_id, raw, self)
                self._allocated += 1
            else:
                self._exhausted_count += 1
                raise StagingPoolExhaustedError(
                    f"staging pool {self.name!r} exhausted "
                    f"(max_buffers={self.max_buffers}, in_use={self._in_use}, "
                    f"quarantined={self._quarantined})"
                )
            self._in_use += 1
            self._acquire_count += 1
            if self._in_use > self._peak_in_use:
                self._peak_in_use = self._in_use
            return buf

    def release(self, buf: StagingBuffer, *, quarantine: bool = False) -> None:
        if buf._pool is not self:
            raise ValueError("staging buffer does not belong to this pool")
        with self._lock:
            if not buf._in_use:
                raise RuntimeError(f"staging buffer {buf.buffer_id} already released")
            buf._in_use = False
            self._in_use -= 1
            if quarantine or self._closing or self._closed:
                if quarantine:
                    buf._quarantined = True
                    self._quarantined += 1
                else:
                    # 停机 drain 阶段直接回收，不再入空闲表
                    self._allocated -= 1
            else:
                self._free.append(buf)

    def begin_shutdown(self) -> None:
        """停止新提交；在途 buffer 仍需等调用方释放后 drain。"""
        with self._lock:
            self._closing = True
            self._allocated -= len(self._free)
            self._free.clear()

    def close(self) -> int:
        """停机收尾，返回仍在途未释放的 buffer 数量（正常 drain 后应为 0）。"""
        with self._lock:
            self._closing = True
            self._closed = True
            self._allocated -= len(self._free)
            self._free.clear()
            return self._in_use

    def stats(self) -> StagingPoolStats:
        with self._lock:
            return StagingPoolStats(
                name=self.name,
                buffer_bytes=self.buffer_bytes,
                max_buffers=self.max_buffers,
                allocated=self._allocated,
                in_use=self._in_use,
                available=len(self._free),
                quarantined=self._quarantined,
                peak_in_use=self._peak_in_use,
                acquire_count=self._acquire_count,
                exhausted_count=self._exhausted_count,
                closed=self._closed,
            )


# ---------------------------------------------------------------------------
# Device Tensor / Mock Tensor / NumPy / Bytearray 统一行读写
# ---------------------------------------------------------------------------


@runtime_checkable
class SyncEvent(Protocol):
    """兼容 torch.cuda.Event / torch_npu.npu.Event / mock event 的最小同步协议。"""

    def synchronize(self) -> None: ...


@runtime_checkable
class RecordableEvent(SyncEvent, Protocol):
    def record(self, stream: Any = None) -> None: ...


@runtime_checkable
class RowBufferProtocol(Protocol):
    """可供自定义 mock device tensor 实现的最小行级 D2H/H2D 协议。"""

    def read_row_into(self, row_idx: int, dst: memoryview, nbytes: int) -> None: ...
    def write_row_from(self, row_idx: int, src: memoryview, nbytes: int) -> None: ...


class MockDeviceTensor:
    """纯 CPU 可运行的模拟设备 2D uint8 张量（`[num_rows, row_bytes]`）。

    用于无 torch/torch-npu 环境下模拟 `CacheEngine.gpu_blocks` 与 `gpu_states`，
    同时记录 D2H/H2D/write 计数与逐行写入历史（便于断言有界重放未覆写已命中 block）。
    """

    def __init__(
        self,
        num_rows: int,
        row_bytes: int,
        *,
        device: str = "mock:npu:0",
        fill_byte: int = 0,
    ) -> None:
        if not _is_positive_int(num_rows) or not _is_positive_int(row_bytes):
            raise ValueError("num_rows and row_bytes must be positive integers")
        self.shape = (num_rows, row_bytes)
        self.dtype = "uint8"
        self.device = device
        self._data = bytearray([fill_byte & 0xFF]) * (num_rows * row_bytes)
        self.d2h_reads: list[tuple[int, int]] = []
        self.h2d_writes: list[tuple[int, int]] = []

    def _row_bounds(self, row_idx: int, nbytes: int) -> tuple[int, int]:
        num_rows, row_bytes = self.shape
        if row_idx < 0 or row_idx >= num_rows:
            raise IndexError(f"row_idx {row_idx} out of range [0, {num_rows})")
        if nbytes < 0 or nbytes > row_bytes:
            raise ValueError(f"nbytes {nbytes} out of range [0, {row_bytes}]")
        base = row_idx * row_bytes
        return base, base + nbytes

    def read_row_into(self, row_idx: int, dst: memoryview, nbytes: int) -> None:
        if len(dst) < nbytes:
            raise ValueError(f"dst too small: {len(dst)} < {nbytes}")
        start, end = self._row_bounds(row_idx, nbytes)
        dst[:nbytes] = memoryview(self._data)[start:end]
        self.d2h_reads.append((row_idx, nbytes))

    def write_row_from(self, row_idx: int, src: memoryview, nbytes: int) -> None:
        if len(src) < nbytes:
            raise ValueError(f"src too small: {len(src)} < {nbytes}")
        start, end = self._row_bounds(row_idx, nbytes)
        memoryview(self._data)[start:end] = src[:nbytes]
        self.h2d_writes.append((row_idx, nbytes))

    def row_bytes(self, row_idx: int, nbytes: int | None = None) -> bytes:
        size = self.shape[1] if nbytes is None else nbytes
        start, end = self._row_bounds(row_idx, size)
        return bytes(self._data[start:end])

    def set_row_bytes(self, row_idx: int, payload: bytes | bytearray | memoryview) -> None:
        view = memoryview(payload).cast("B")
        start, end = self._row_bounds(row_idx, len(view))
        memoryview(self._data)[start:end] = view

    def row_view(self, row_idx: int) -> memoryview:
        start, end = self._row_bounds(row_idx, self.shape[1])
        return memoryview(self._data)[start:end]


def _is_torch_tensor(obj: Any) -> bool:
    cls = type(obj)
    return cls.__module__.startswith("torch") and hasattr(obj, "detach") and hasattr(obj, "cpu")


def _is_numpy_array(obj: Any) -> bool:
    cls = type(obj)
    return cls.__module__.startswith("numpy") and hasattr(obj, "tobytes") and hasattr(obj, "ndim")


def _row_view_from_byte_table(table: Any, row_idx: int, nbytes: int) -> memoryview | None:
    """若 table 是 list[bytearray] / 2D numpy uint8 / CPU byte-buffer 序列，返回该行前 nbytes 的 1D uint8 memoryview。"""
    if isinstance(table, Sequence) and not isinstance(table, (bytes, bytearray, memoryview, str)):
        row = table[row_idx]
        mv = memoryview(row).cast("B")
        if len(mv) < nbytes:
            raise ValueError(f"row {row_idx} has {len(mv)} bytes, need {nbytes}")
        return mv[:nbytes]
    if _is_numpy_array(table):
        if table.ndim != 2:
            raise ValueError(f"expected 2D numpy array, got ndim={table.ndim}")
        row = table[row_idx]
        mv = memoryview(row).cast("B")
        if len(mv) < nbytes:
            raise ValueError(f"numpy row {row_idx} has {len(mv)} bytes, need {nbytes}")
        return mv[:nbytes]
    return None


def copy_row_d2h(
    device_table: Any,
    row_idx: int,
    dst: memoryview,
    nbytes: int,
    *,
    compute_event: SyncEvent | None = None,
) -> None:
    """从设备/宿主 2D uint8 表读取单行前 `nbytes` 字节到 `dst[:nbytes]`。"""
    if compute_event is not None:
        compute_event.synchronize()
    if nbytes == 0:
        return
    if len(dst) < nbytes:
        raise ValueError(f"destination buffer too small: {len(dst)} < {nbytes}")

    if isinstance(device_table, RowBufferProtocol):
        device_table.read_row_into(row_idx, dst, nbytes)
        return

    if _is_torch_tensor(device_table):
        import torch  # lazy import: CI 无 torch 时不触发

        row = device_table[row_idx]
        flat = row.contiguous().view(-1).view(torch.uint8)
        if flat.numel() < nbytes:
            raise ValueError(f"torch row {row_idx} has {flat.numel()} bytes, need {nbytes}")
        host_slice = flat[:nbytes].detach().to(device="cpu", non_blocking=False).contiguous()
        try:
            dst[:nbytes] = memoryview(host_slice.numpy()).cast("B")
        except Exception:
            dst[:nbytes] = bytes(host_slice.tolist())
        return

    mv = _row_view_from_byte_table(device_table, row_idx, nbytes)
    if mv is not None:
        dst[:nbytes] = mv
        return

    raise TypeError(f"unsupported device table type for D2H read: {type(device_table)!r}")


def copy_row_h2d(
    src: memoryview,
    device_table: Any,
    row_idx: int,
    nbytes: int,
    *,
    h2d_event: RecordableEvent | None = None,
) -> None:
    """将 `src[:nbytes]` 写入设备/宿主 2D uint8 表指定行前 `nbytes` 字节。"""
    if nbytes == 0:
        return
    if len(src) < nbytes:
        raise ValueError(f"source buffer too small: {len(src)} < {nbytes}")

    if isinstance(device_table, RowBufferProtocol):
        device_table.write_row_from(row_idx, src, nbytes)
    elif _is_torch_tensor(device_table):
        import torch  # lazy import: CI 无 torch 时不触发

        row = device_table[row_idx]
        flat = row.view(-1).view(torch.uint8)
        if flat.numel() < nbytes:
            raise ValueError(f"torch row {row_idx} has {flat.numel()} bytes, need {nbytes}")
        host_tensor = torch.frombuffer(bytearray(src[:nbytes]), dtype=torch.uint8)
        flat[:nbytes].copy_(host_tensor, non_blocking=False)
    else:
        mv = _row_view_from_byte_table(device_table, row_idx, nbytes)
        if mv is None:
            raise TypeError(f"unsupported device table type for H2D write: {type(device_table)!r}")
        mv[:nbytes] = src[:nbytes]

    if h2d_event is not None:
        h2d_event.record()
        h2d_event.synchronize()


# ---------------------------------------------------------------------------
# Block Page 原生字节 gather / scatter
# ---------------------------------------------------------------------------


def gather_block_page_to_staging(
    gpu_blocks: Any,
    block_id: int,
    layout: BlockPageLayout,
    staging_view: memoryview,
    *,
    compute_event: SyncEvent | None = None,
    allow_zero_block_id: bool = False,
) -> memoryview:
    """将物理页 `gpu_blocks[block_id]` 的原生字节 gather 到 host staging buffer。"""
    if not allow_zero_block_id and block_id <= 0:
        raise ValueError(
            f"DeepInfer BlockManager reserves block_id=0 (block_manager.hpp:155); got {block_id}"
        )
    if block_id < 0:
        raise ValueError(f"block_id must be non-negative, got {block_id}")
    nbytes = layout.bytes_per_block
    if len(staging_view) < nbytes:
        raise ValueError(f"staging_view too small: {len(staging_view)} < {nbytes}")
    target = staging_view[:nbytes]
    copy_row_d2h(gpu_blocks, block_id, target, nbytes, compute_event=compute_event)
    return target


def scatter_block_page_from_staging(
    staging_view: memoryview,
    gpu_blocks: Any,
    block_id: int,
    layout: BlockPageLayout,
    *,
    h2d_event: RecordableEvent | None = None,
    allow_zero_block_id: bool = False,
) -> None:
    """校验长度后，将 host staging buffer 中的原生页字节 scatter 到 `gpu_blocks[block_id]`。"""
    if not allow_zero_block_id and block_id <= 0:
        raise ValueError(
            f"DeepInfer BlockManager reserves block_id=0 (block_manager.hpp:155); got {block_id}"
        )
    if block_id < 0:
        raise ValueError(f"block_id must be non-negative, got {block_id}")
    nbytes = layout.bytes_per_block
    if len(staging_view) != nbytes:
        raise ValueError(
            f"block page byte length mismatch: got {len(staging_view)}, expected {nbytes}"
        )
    copy_row_h2d(staging_view, gpu_blocks, block_id, nbytes, h2d_event=h2d_event)


# ---------------------------------------------------------------------------
# SWA StateBlock / Ring 快照序列化与反序列化
# ---------------------------------------------------------------------------


def _ring_transfer_layer(
    src_layer: memoryview,
    dst_layer: memoryview,
    *,
    src_ring_size: int,
    dst_ring_size: int,
    window_tokens: int,
    bytes_per_token: int,
    last_hit_position: int,
) -> None:
    """在两个 ring buffer 间按逻辑位置 `[last_hit_position - window_tokens, last_hit_position)` 重排拷贝。

    精确等价于：
    - `3rdparty/deepinfer/deepinfer/model_executor/layers/tilelang_ops/state_cache.py:37-45`
      (`select_state_slice_ref`: `src_ring_size=kvstore`, `dst_ring_size=inference`)
    - `3rdparty/deepinfer/deepinfer/model_executor/layers/tilelang_ops/state_cache.py:73-81`
      (`load_state_to_cache_ref`: `src_ring_size=inference`, `dst_ring_size=kvstore`)

    按 wrap 边界切分为至多 3 段连续切片拷贝，避免逐 token Python 循环。
    """
    pos = last_hit_position - window_tokens
    remaining = window_tokens
    while remaining > 0:
        src_slot = pos % src_ring_size
        dst_slot = pos % dst_ring_size
        step = min(remaining, src_ring_size - src_slot, dst_ring_size - dst_slot)
        src_off = src_slot * bytes_per_token
        dst_off = dst_slot * bytes_per_token
        span = step * bytes_per_token
        dst_layer[dst_off : dst_off + span] = src_layer[src_off : src_off + span]
        pos += step
        remaining -= step


def serialize_swa_state_to_staging(
    gpu_states: Any,
    state_id: int,
    last_hit_position: int,
    layout: SwaStateLayout,
    staging_view: memoryview,
    *,
    compute_event: SyncEvent | None = None,
    require_grain_aligned: bool = True,
) -> memoryview:
    """将 `gpu_states[state_id]` 的 stored SWA 区序列化为 `state_size_to_disk` 字节的 inference ring 快照。

    对应 `GPUCacheInterface.select_state_slice_to_store`（`cache_engine.py:709-764`）：
    - 仅读取前部 stored SWA 区（`[0 : swa_store_total_bytes_kvstore_pad]`），排除 dropped 区；
    - `require_grain_aligned=True` 时要求 `last_hit_position` 为 128 的正整数倍；
    - extra-state 关闭时直接整段拷贝并清零每层尾部 32B 对齐 pad；
    - extra-state 开启时按 `select_state_slice_ref` 将 kvstore ring 重排为 inference ring。
    """
    if state_id < 0:
        raise ValueError(f"state_id must be non-negative, got {state_id}")
    if last_hit_position <= 0:
        raise ValueError(f"last_hit_position must be positive, got {last_hit_position}")
    if require_grain_aligned and last_hit_position % LOGICAL_TOKENS_PER_PAGE != 0:
        raise ValueError(
            f"last_hit_position ({last_hit_position}) must be a multiple of "
            f"{LOGICAL_TOKENS_PER_PAGE} (cache_engine.py:733)"
        )

    out_bytes = layout.state_size_to_disk
    if len(staging_view) < out_bytes:
        raise ValueError(f"staging_view too small: {len(staging_view)} < {out_bytes}")
    out_view = staging_view[:out_bytes]
    if out_bytes == 0:
        return out_view

    kv_stored_bytes = layout.swa_store_total_bytes_kvstore_pad
    layer_inf = layout.swa_bytes_per_layer_inference
    layer_inf_pad = layout.swa_bytes_per_layer_inference_pad
    pad_len = layer_inf_pad - layer_inf

    if not layout.uses_extra_state_ring:
        copy_row_d2h(gpu_states, state_id, out_view, out_bytes, compute_event=compute_event)
        if pad_len > 0:
            zeros = bytes(pad_len)
            for layer_idx in range(layout.swa_store_num_layer):
                pad_start = layer_idx * layer_inf_pad + layer_inf
                out_view[pad_start : pad_start + pad_len] = zeros
        return out_view

    # extra-state 模式：先将 stored SWA 的 kvstore ring 读到临时宿主缓冲，再按层重排到 out_view
    kv_host = bytearray(kv_stored_bytes)
    kv_view = memoryview(kv_host)
    copy_row_d2h(gpu_states, state_id, kv_view, kv_stored_bytes, compute_event=compute_event)

    layer_kv = layout.swa_bytes_per_layer_kvstore
    layer_kv_pad = layout.swa_bytes_per_layer_kvstore_pad
    zeros = bytes(pad_len) if pad_len > 0 else b""
    for layer_idx in range(layout.swa_store_num_layer):
        src_start = layer_idx * layer_kv_pad
        dst_start = layer_idx * layer_inf_pad
        src_layer = kv_view[src_start : src_start + layer_kv]
        dst_layer = out_view[dst_start : dst_start + layer_inf]
        _ring_transfer_layer(
            src_layer,
            dst_layer,
            src_ring_size=layout.swa_block_size_kvstore,
            dst_ring_size=layout.swa_block_size_inference,
            window_tokens=layout.swa_block_size_inference,
            bytes_per_token=layout.swa_bytes_per_token,
            last_hit_position=last_hit_position,
        )
        if pad_len > 0:
            out_view[dst_start + layer_inf : dst_start + layer_inf_pad] = zeros
    return out_view


def deserialize_swa_state_from_staging(
    staging_view: memoryview,
    gpu_states: Any,
    state_id: int,
    last_hit_position: int,
    layout: SwaStateLayout,
    *,
    h2d_event: RecordableEvent | None = None,
    require_grain_aligned: bool = True,
) -> None:
    """将 host staging 中的 SWA inference ring 快照反序列化并 H2D 写回 `gpu_states[state_id]`。

    对应 `GPUCacheInterface.load_state_from_store_to_prefill_cache`（`cache_engine.py:767-794`）：
    - 严格校验 `len(staging_view) == layout.state_size_to_disk`；
    - 只写前部 stored SWA 区，保留 dropped 区（YOCO consumer SWA + compression state）不被改写。
    """
    if state_id < 0:
        raise ValueError(f"state_id must be non-negative, got {state_id}")
    if last_hit_position <= 0:
        raise ValueError(f"last_hit_position must be positive, got {last_hit_position}")
    if require_grain_aligned and last_hit_position % LOGICAL_TOKENS_PER_PAGE != 0:
        raise ValueError(
            f"last_hit_position ({last_hit_position}) must be a multiple of "
            f"{LOGICAL_TOKENS_PER_PAGE} (cache_engine.py:733)"
        )

    expected = layout.state_size_to_disk
    if len(staging_view) != expected:
        raise ValueError(
            f"SWA snapshot byte length mismatch: got {len(staging_view)}, expected {expected}"
        )
    if expected == 0:
        return

    if not layout.uses_extra_state_ring:
        copy_row_h2d(staging_view, gpu_states, state_id, expected, h2d_event=h2d_event)
        return

    kv_stored_bytes = layout.swa_store_total_bytes_kvstore_pad
    kv_host = bytearray(kv_stored_bytes)
    kv_view = memoryview(kv_host)
    # 先保留 stored SWA 区中本窗口未覆盖的其它 ring slot（与 tilelang load_state_to_cache 一致）
    copy_row_d2h(gpu_states, state_id, kv_view, kv_stored_bytes)

    layer_kv = layout.swa_bytes_per_layer_kvstore
    layer_kv_pad = layout.swa_bytes_per_layer_kvstore_pad
    layer_inf = layout.swa_bytes_per_layer_inference
    layer_inf_pad = layout.swa_bytes_per_layer_inference_pad
    for layer_idx in range(layout.swa_store_num_layer):
        src_start = layer_idx * layer_inf_pad
        dst_start = layer_idx * layer_kv_pad
        src_layer = staging_view[src_start : src_start + layer_inf]
        dst_layer = kv_view[dst_start : dst_start + layer_kv]
        _ring_transfer_layer(
            src_layer,
            dst_layer,
            src_ring_size=layout.swa_block_size_inference,
            dst_ring_size=layout.swa_block_size_kvstore,
            window_tokens=layout.swa_block_size_inference,
            bytes_per_token=layout.swa_bytes_per_token,
            last_hit_position=last_hit_position,
        )

    copy_row_h2d(kv_view, gpu_states, state_id, kv_stored_bytes, h2d_event=h2d_event)


def zero_swa_stored_region(
    gpu_states: Any,
    state_id: int,
    layout: SwaStateLayout,
    *,
    h2d_event: RecordableEvent | None = None,
) -> None:
    """清零 `gpu_states[state_id]` 的 stored SWA 区（用于 SWA miss / bounded replay 防脏读）。"""
    if state_id < 0:
        raise ValueError(f"state_id must be non-negative, got {state_id}")
    kv_stored_bytes = layout.swa_store_total_bytes_kvstore_pad
    if kv_stored_bytes == 0:
        return
    zeros = memoryview(bytearray(kv_stored_bytes))
    copy_row_h2d(zeros, gpu_states, state_id, kv_stored_bytes, h2d_event=h2d_event)


def resolve_shard_tables(
    tables: Any,
    expected_shards: tuple[str, ...],
) -> dict[str, Any]:
    """将单张表或 `shard -> table` 映射归一化为完整分片字典并校验覆盖全部必需 shard。"""
    if isinstance(tables, Mapping):
        missing = [s for s in expected_shards if s not in tables]
        if missing:
            raise KeyError(f"missing required shards {missing}; have {sorted(tables)}")
        return {s: tables[s] for s in expected_shards}
    if len(expected_shards) == 1:
        return {expected_shards[0]: tables}
    raise TypeError(
        f"multi-shard layout {expected_shards} requires a mapping of shard_id -> table"
    )
