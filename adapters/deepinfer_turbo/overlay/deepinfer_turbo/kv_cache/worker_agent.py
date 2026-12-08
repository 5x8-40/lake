# SPDX-License-Identifier: Apache-2.0
"""Worker-side KV cache execution agent for DeepInfer-turbo L2 pooling.

Matches the ``0002-worker-py.patch`` contract in ``deepinfer/worker/base.py``:
- ``WorkerKVAgent.from_worker(worker, **kwargs)`` lazily initializes the agent
  inside each worker process (including ``CP > 1`` multi-process workers where
  ``gpu_states`` is not directly reachable by attribute path from EngineCore).
- ``agent.handle(action, **kwargs)`` serves ``init``, ``info``, ``exists``,
  ``load``, ``store``, ``stats``, and ``close`` (alias ``shutdown``).
- ``WorkerKVAgent.participate_collective_fallback(action, ...)`` ensures that a
  slave rank failing before or during a collective action still posts ``0`` to
  the CPU Gloo ``all_reduce(MIN)`` barrier so healthy ranks never deadlock.
"""

from __future__ import annotations

import ctypes
import logging
import mmap
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Protocol

from .transfer.backends.mooncake_dual_pool import (
    DualPoolConfig,
    DualPoolMooncakeBackend,
)

logger = logging.getLogger(__name__)

ALIGN_2MIB: int = 2 << 20  # 2 MiB alignment matching cache_engine.py
DEFAULT_STAGING_MB: int = 256
COLLECTIVE_ACTIONS: frozenset[str] = frozenset({"exists", "load"})


def is_2mib_aligned(ptr: int) -> bool:
    """Return True if *ptr* is non-zero and 2 MiB aligned."""
    return ptr > 0 and (ptr % ALIGN_2MIB) == 0


def _tensor_row_nbytes(tensor: Any) -> int:
    if tensor is None:
        return 0
    if hasattr(tensor, "shape") and len(tensor.shape) >= 2:
        # 2D [num_slots, row_bytes] or multi-dim [num_slots, ...]
        elem_size = int(getattr(tensor, "element_size", lambda: 1)()) if callable(getattr(tensor, "element_size", None)) else int(getattr(tensor, "itemsize", 1))
        row_elems = 1
        for dim in tensor.shape[1:]:
            row_elems *= int(dim)
        return row_elems * elem_size
    if isinstance(tensor, Sequence) and len(tensor) > 0:
        return len(tensor[0])
    return 0


def _tensor_shape(tensor: Any) -> tuple[int, ...]:
    if tensor is None:
        return ()
    if hasattr(tensor, "shape"):
        return tuple(int(d) for d in tensor.shape)
    if isinstance(tensor, Sequence):
        if len(tensor) == 0:
            return (0,)
        return (len(tensor), len(tensor[0]))
    return ()


def _tensor_data_ptr(tensor: Any) -> int:
    if tensor is None:
        return 0
    dp = getattr(tensor, "data_ptr", None)
    if callable(dp):
        return int(dp())
    arr_if = getattr(tensor, "__array_interface__", None)
    if isinstance(arr_if, Mapping) and "data" in arr_if:
        return int(arr_if["data"][0])
    return 0


def _copy_row_to_staging(tensor: Any, row_idx: int, dest_mv: memoryview) -> None:
    """Copy a single row from an NPU/CPU tensor or mock buffer into *dest_mv*."""
    row = tensor[row_idx]
    if isinstance(row, (bytes, bytearray, memoryview)):
        dest_mv[:] = row
        return
    # PyTorch Tensor (CPU / NPU / CUDA)
    if hasattr(row, "detach") and hasattr(row, "cpu"):
        cpu_row = row.detach().reshape(-1).contiguous().to("cpu", non_blocking=False)
        try:
            import torch

            raw = cpu_row.view(torch.uint8).numpy().tobytes()
        except Exception:
            raw = bytes(cpu_row.tolist())
        dest_mv[:] = raw
        return
    # NumPy ndarray
    if hasattr(row, "tobytes"):
        dest_mv[:] = row.tobytes()
        return
    raise TypeError(f"unsupported tensor row type: {type(row)!r}")


def _copy_staging_to_row(src_mv: memoryview, tensor: Any, row_idx: int) -> None:
    """Copy bytes from *src_mv* into a single row of an NPU/CPU tensor or mock buffer."""
    row = tensor[row_idx]
    if isinstance(row, bytearray):
        row[:] = src_mv
        return
    if isinstance(row, memoryview):
        row[:] = src_mv
        return
    if hasattr(row, "copy_") and hasattr(row, "device"):
        import torch

        src_u8 = torch.frombuffer(bytearray(src_mv), dtype=torch.uint8)
        typed = src_u8.view(row.dtype).reshape(row.shape)
        row.copy_(typed.to(row.device, non_blocking=True), non_blocking=True)
        return
    if hasattr(row, "dtype") and hasattr(row, "shape"):
        import numpy as np

        arr = np.frombuffer(src_mv, dtype=row.dtype).reshape(row.shape)
        tensor[row_idx] = arr
        return
    raise TypeError(f"unsupported tensor row type: {type(row)!r}")


def _sync_device_if_needed(tensor: Any) -> None:
    """Synchronize NPU/CUDA device stream after async copy when running on torch."""
    if tensor is None or not hasattr(tensor, "device"):
        return
    dev_type = getattr(tensor.device, "type", "")
    if dev_type == "npu":
        import torch

        if hasattr(torch, "npu") and hasattr(torch.npu, "synchronize"):
            torch.npu.synchronize()
    elif dev_type == "cuda":
        import torch

        if hasattr(torch, "cuda") and hasattr(torch.cuda, "synchronize"):
            torch.cuda.synchronize()


@dataclass(frozen=True)
class StagingSlice:
    """A borrowed sub-slice inside a 2 MiB-aligned ``HostStagingPool``."""

    offset: int
    size: int
    ptr: int
    view: memoryview


class HostStagingPool:
    """2 MiB-aligned host staging buffer pool registered once with Mooncake.

    Uses anonymous ``mmap`` + alignment padding so ``base_ptr % (2 << 20) == 0``
    holds deterministically on Linux without requiring ``torch`` at import time.
    """

    def __init__(self, capacity_bytes: int, *, alignment: int = ALIGN_2MIB) -> None:
        if capacity_bytes <= 0:
            raise ValueError(f"capacity_bytes must be > 0, got {capacity_bytes}")
        if alignment <= 0 or (alignment & (alignment - 1)) != 0:
            raise ValueError(f"alignment must be a positive power of two, got {alignment}")
        self.alignment = alignment
        # Round capacity up to alignment for clean RDMA/ADXL MR registration.
        self.capacity_bytes = ((capacity_bytes + alignment - 1) // alignment) * alignment
        self._mm = mmap.mmap(-1, self.capacity_bytes + alignment)
        raw_buf = (ctypes.c_char * (self.capacity_bytes + alignment)).from_buffer(self._mm)
        raw_ptr = ctypes.addressof(raw_buf)
        self._pad = (-raw_ptr) % alignment
        self.base_ptr: int = raw_ptr + self._pad
        # Keep ctypes wrapper alive for the lifetime of the mmap.
        self._raw_buf = raw_buf
        self._base_mv = memoryview(self._mm)[self._pad : self._pad + self.capacity_bytes]

        self._lock = threading.RLock()
        self._in_use_ranges: list[tuple[int, int]] = []
        self._closed = False

    def _in_use_bytes_locked(self) -> int:
        return sum(end - start for start, end in self._in_use_ranges)

    @property
    def in_use_bytes(self) -> int:
        with self._lock:
            return self._in_use_bytes_locked()

    @property
    def is_aligned_2mib(self) -> bool:
        return is_2mib_aligned(self.base_ptr)

    def _find_free_offset(self, size: int) -> int:
        # Align each sub-slice to 64 bytes for clean SIMD/DMA access.
        aligned_size = (size + 63) & ~63
        cursor = 0
        for start, end in sorted(self._in_use_ranges):
            if cursor + aligned_size <= start:
                self._in_use_ranges.append((cursor, cursor + aligned_size))
                return cursor
            cursor = max(cursor, end)
        if cursor + aligned_size <= self.capacity_bytes:
            self._in_use_ranges.append((cursor, cursor + aligned_size))
            return cursor
        raise MemoryError(
            f"HostStagingPool exhausted: requested={aligned_size}, "
            f"capacity={self.capacity_bytes}, in_use={self._in_use_bytes_locked()}"
        )

    @contextmanager
    def acquire(self, size: int) -> Iterator[StagingSlice]:
        """Borrow a contiguous staging slice of *size* bytes."""
        if size <= 0:
            raise ValueError(f"size must be > 0, got {size}")
        with self._lock:
            if self._closed:
                raise RuntimeError("HostStagingPool is closed")
            offset = self._find_free_offset(size)
            aligned_size = (size + 63) & ~63
        view = self._base_mv[offset : offset + size]
        try:
            yield StagingSlice(
                offset=offset,
                size=size,
                ptr=self.base_ptr + offset,
                view=view,
            )
        finally:
            view.release()
            with self._lock:
                try:
                    self._in_use_ranges.remove((offset, offset + aligned_size))
                except ValueError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._in_use_ranges.clear()
        self._base_mv.release()
        self._raw_buf = None
        self._mm.close()


class TransportAdapter(Protocol):
    """Data-plane adapter between worker tensors and DualPoolMooncakeBackend."""

    def register(self, backend: DualPoolMooncakeBackend) -> bool: ...
    def unregister(self, backend: DualPoolMooncakeBackend) -> None: ...
    def load(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
    ) -> tuple[bool, int, bool]: ...
    def store(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
        on_hbm_copied: Callable[[], None] | None = None,
    ) -> tuple[bool, int, bool]: ...
    def stats(self) -> dict[str, int]: ...
    def close(self) -> None: ...


class HostStagingTransportAdapter:
    """Phase 1 baseline transport using a 2 MiB-aligned ``HostStagingPool``."""

    def __init__(self, staging_pool: HostStagingPool) -> None:
        self.pool = staging_pool
        self._registered = False

    def register(self, backend: DualPoolMooncakeBackend) -> bool:
        if self._registered:
            return True
        ok = backend.register_buffer(self.pool.base_ptr, self.pool.capacity_bytes)
        self._registered = ok
        return ok

    def unregister(self, backend: DualPoolMooncakeBackend) -> None:
        if self._registered:
            backend.unregister_buffer(self.pool.base_ptr)
            self._registered = False

    def load(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
    ) -> tuple[bool, int, bool]:
        blk_nbytes = _tensor_row_nbytes(gpu_blocks) if block_ids else 0
        st_nbytes = _tensor_row_nbytes(gpu_states) if (state_slot is not None and state_key) else 0
        total_kv_bytes = blk_nbytes * len(block_ids)
        total_bytes = total_kv_bytes + st_nbytes
        if total_bytes <= 0:
            return True, 0, False

        with self.pool.acquire(total_bytes) as sl:
            kv_ptrs = [sl.ptr + i * blk_nbytes for i in range(len(block_ids))]
            kv_sizes = [blk_nbytes] * len(block_ids)
            st_ptr = (sl.ptr + total_kv_bytes) if st_nbytes > 0 else None

            blk_res, st_res = backend.batch_get_dual(
                kv_keys=kv_keys,
                kv_ptrs=kv_ptrs,
                kv_sizes=kv_sizes,
                state_key=state_key if st_nbytes > 0 else None,
                state_ptr=st_ptr,
                state_size=st_nbytes if st_nbytes > 0 else None,
            )

            if len(blk_res) != len(block_ids) or any(r != blk_nbytes for r in blk_res):
                return False, 0, False
            if st_nbytes > 0 and st_res != st_nbytes:
                return False, 0, False

            for i, bid in enumerate(block_ids):
                seg = sl.view[i * blk_nbytes : (i + 1) * blk_nbytes]
                _copy_staging_to_row(seg, gpu_blocks, bid)
            if st_nbytes > 0 and state_slot is not None:
                st_seg = sl.view[total_kv_bytes : total_kv_bytes + st_nbytes]
                _copy_staging_to_row(st_seg, gpu_states, state_slot)

            _sync_device_if_needed(gpu_blocks)
            if st_nbytes > 0:
                _sync_device_if_needed(gpu_states)
            return True, len(block_ids), st_nbytes > 0

    def store(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
        on_hbm_copied: Callable[[], None] | None = None,
    ) -> tuple[bool, int, bool]:
        blk_nbytes = _tensor_row_nbytes(gpu_blocks) if block_ids else 0
        st_nbytes = _tensor_row_nbytes(gpu_states) if (state_slot is not None and state_key) else 0
        total_kv_bytes = blk_nbytes * len(block_ids)
        total_bytes = total_kv_bytes + st_nbytes
        if total_bytes <= 0:
            if on_hbm_copied is not None:
                on_hbm_copied()
            return True, 0, False

        with self.pool.acquire(total_bytes) as sl:
            for i, bid in enumerate(block_ids):
                seg = sl.view[i * blk_nbytes : (i + 1) * blk_nbytes]
                _copy_row_to_staging(gpu_blocks, bid, seg)
            if st_nbytes > 0 and state_slot is not None:
                st_seg = sl.view[total_kv_bytes : total_kv_bytes + st_nbytes]
                _copy_row_to_staging(gpu_states, state_slot, st_seg)

            # HBM data is now safely snapshotted in host staging; caller can
            # unpin HBM blocks / state_slot immediately without waiting for network IO.
            if on_hbm_copied is not None:
                on_hbm_copied()

            kv_ptrs = [sl.ptr + i * blk_nbytes for i in range(len(block_ids))]
            kv_sizes = [blk_nbytes] * len(block_ids)
            st_ptr = (sl.ptr + total_kv_bytes) if st_nbytes > 0 else None

            blk_rc, st_rc = backend.batch_put_dual(
                kv_keys=kv_keys,
                kv_ptrs=kv_ptrs,
                kv_sizes=kv_sizes,
                state_key=state_key if st_nbytes > 0 else None,
                state_ptr=st_ptr,
                state_size=st_nbytes if st_nbytes > 0 else None,
            )
            ok = blk_rc == 0 and st_rc == 0
            return ok, len(block_ids) if blk_rc == 0 else 0, (st_nbytes > 0 and st_rc == 0)

    def stats(self) -> dict[str, int]:
        return {
            "staging_capacity_bytes": self.pool.capacity_bytes,
            "staging_in_use_bytes": self.pool.in_use_bytes,
            "staging_aligned_2mib": 1 if self.pool.is_aligned_2mib else 0,
        }

    def close(self) -> None:
        self.pool.close()


class DirectHbmTransportAdapter:
    """Zero-copy transport skeleton targeting 2 MiB-aligned NPU HBM buffers.

    Validates the 2 MiB alignment guaranteed by ``0002-worker-py.patch`` and
    registers ``gpu_blocks`` / ``gpu_states`` directly for AscendDirect/RDMA.
    """

    def __init__(self, gpu_blocks: Any, gpu_states: Any = None) -> None:
        self._gpu_blocks = gpu_blocks
        self._gpu_states = gpu_states
        self._registered_ptrs: list[int] = []

    def register(self, backend: DualPoolMooncakeBackend) -> bool:
        for tensor in (self._gpu_blocks, self._gpu_states):
            if tensor is None:
                continue
            ptr = _tensor_data_ptr(tensor)
            if not is_2mib_aligned(ptr):
                raise ValueError(
                    f"DirectHbmTransportAdapter requires 2 MiB aligned HBM tensor, got ptr={ptr:#x}"
                )
            nbytes = int(getattr(tensor, "nbytes", 0))
            if nbytes <= 0:
                shape = _tensor_shape(tensor)
                nbytes = shape[0] * _tensor_row_nbytes(tensor) if shape else 0
            if not backend.register_buffer(ptr, nbytes):
                self.unregister(backend)
                return False
            self._registered_ptrs.append(ptr)
        return True

    def unregister(self, backend: DualPoolMooncakeBackend) -> None:
        for ptr in self._registered_ptrs:
            backend.unregister_buffer(ptr)
        self._registered_ptrs.clear()

    def load(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
    ) -> tuple[bool, int, bool]:
        blk_base = _tensor_data_ptr(gpu_blocks)
        blk_nbytes = _tensor_row_nbytes(gpu_blocks) if block_ids else 0
        kv_ptrs = [blk_base + bid * blk_nbytes for bid in block_ids]
        kv_sizes = [blk_nbytes] * len(block_ids)

        st_nbytes = _tensor_row_nbytes(gpu_states) if (state_slot is not None and state_key) else 0
        st_ptr = (_tensor_data_ptr(gpu_states) + state_slot * st_nbytes) if (st_nbytes > 0 and state_slot is not None) else None

        blk_res, st_res = backend.batch_get_dual(
            kv_keys=kv_keys,
            kv_ptrs=kv_ptrs,
            kv_sizes=kv_sizes,
            state_key=state_key if st_nbytes > 0 else None,
            state_ptr=st_ptr,
            state_size=st_nbytes if st_nbytes > 0 else None,
        )
        ok = (
            len(blk_res) == len(block_ids)
            and all(r == blk_nbytes for r in blk_res)
            and (st_nbytes == 0 or st_res == st_nbytes)
        )
        return ok, len(block_ids) if ok else 0, ok and st_nbytes > 0

    def store(
        self,
        backend: DualPoolMooncakeBackend,
        *,
        gpu_blocks: Any,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        gpu_states: Any,
        state_slot: int | None,
        state_key: str | None,
        on_hbm_copied: Callable[[], None] | None = None,
    ) -> tuple[bool, int, bool]:
        blk_base = _tensor_data_ptr(gpu_blocks)
        blk_nbytes = _tensor_row_nbytes(gpu_blocks) if block_ids else 0
        kv_ptrs = [blk_base + bid * blk_nbytes for bid in block_ids]
        kv_sizes = [blk_nbytes] * len(block_ids)

        st_nbytes = _tensor_row_nbytes(gpu_states) if (state_slot is not None and state_key) else 0
        st_ptr = (_tensor_data_ptr(gpu_states) + state_slot * st_nbytes) if (st_nbytes > 0 and state_slot is not None) else None

        blk_rc, st_rc = backend.batch_put_dual(
            kv_keys=kv_keys,
            kv_ptrs=kv_ptrs,
            kv_sizes=kv_sizes,
            state_key=state_key if st_nbytes > 0 else None,
            state_ptr=st_ptr,
            state_size=st_nbytes if st_nbytes > 0 else None,
        )
        if on_hbm_copied is not None:
            on_hbm_copied()
        ok = blk_rc == 0 and st_rc == 0
        return ok, len(block_ids) if blk_rc == 0 else 0, (st_nbytes > 0 and st_rc == 0)

    def stats(self) -> dict[str, int]:
        return {"direct_hbm_registered_buffers": len(self._registered_ptrs)}

    def close(self) -> None:
        self._registered_ptrs.clear()


def _resolve_cp_info(worker: Any) -> tuple[int, int, Any]:
    """Extract ``(cp_rank, cp_size, cpu_cp_group)`` from *worker* best-effort."""
    cp_size = int(getattr(worker, "cp_size", 1) or 1)
    cp_rank = int(getattr(worker, "cp_rank", 0) or 0)
    cp_group = getattr(worker, "cpu_cp_group", None)
    if cp_group is None:
        pg = getattr(worker, "parallel_group", None) or getattr(worker, "pg", None)
        if pg is not None:
            cp_group = getattr(pg, "cpu_cp_group", None)
            cp_size = int(getattr(pg, "cp_size", cp_size) or cp_size)
            cp_rank = int(getattr(pg, "cp_rank", cp_rank) or cp_rank)
    return cp_rank, cp_size, cp_group


def _default_cpu_all_reduce_min(values: list[int], cp_group: Any) -> list[int]:
    """Run an integer ``MIN`` all-reduce across *cp_group*."""
    if cp_group is None:
        return list(values)
    # Support injectable mock group with explicit all_reduce_min method.
    fn = getattr(cp_group, "all_reduce_min", None)
    if callable(fn):
        return [int(x) for x in fn(list(values))]
    # Support standard torch.distributed ProcessGroup.
    import torch
    import torch.distributed as dist

    t = torch.tensor(values, dtype=torch.int32, device="cpu")
    dist.all_reduce(t, op=dist.ReduceOp.MIN, group=cp_group)
    return [int(x) for x in t.tolist()]


class WorkerKVAgent:
    """Per-worker L2 KV cache agent invoked via ``WorkerBase.kv_ext_call``."""

    def __init__(
        self,
        worker: Any,
        *,
        backend: DualPoolMooncakeBackend,
        transport: TransportAdapter | None = None,
        cp_all_reduce_min: Callable[[list[int], Any], list[int]] | None = None,
        auto_init: bool = True,
    ) -> None:
        self.worker = worker
        self.backend = backend
        self._cp_rank, self._cp_size, self._cp_group = _resolve_cp_info(worker)
        self._all_reduce_min = cp_all_reduce_min or _default_cpu_all_reduce_min

        if transport is not None:
            self.transport = transport
        elif backend.config.direct_hbm:
            gpu_blocks, gpu_states = self._get_cache_tensors()
            self.transport = DirectHbmTransportAdapter(gpu_blocks, gpu_states)
        else:
            staging_bytes = backend.config.staging_mb << 20
            self.transport = HostStagingTransportAdapter(HostStagingPool(staging_bytes))

        self._lock = threading.RLock()
        self._initialized = False
        self._closed = False
        self._counters: dict[str, int] = {
            "exists_calls": 0,
            "load_calls": 0,
            "load_blocks": 0,
            "load_errors": 0,
            "store_calls": 0,
            "store_blocks": 0,
            "store_errors": 0,
        }
        if auto_init:
            self.handle("init")

    @classmethod
    def from_worker(
        cls,
        worker: Any,
        *,
        config: DualPoolConfig | Mapping[str, Any] | None = None,
        backend: DualPoolMooncakeBackend | None = None,
        transport: TransportAdapter | None = None,
        cp_all_reduce_min: Callable[[list[int], Any], list[int]] | None = None,
        auto_init: bool = True,
        **extra_kwargs: Any,
    ) -> WorkerKVAgent:
        """Factory called lazily by ``WorkerBase.kv_ext_call``."""
        if extra_kwargs:
            logger.debug(
                "[WorkerKVAgent] ignoring unexpected from_worker kwargs: %s",
                sorted(extra_kwargs),
            )
        if backend is None:
            raw_cfg = config
            if raw_cfg is None:
                raw_cfg = getattr(worker, "kv_transfer_config", None)
                if raw_cfg is None:
                    engine_cfg = getattr(worker, "model_config", None) or getattr(worker, "config", None)
                    raw_cfg = getattr(engine_cfg, "kv_transfer_config", None)
            dual_cfg = (
                DualPoolConfig.from_moriio_config(raw_cfg)
                if raw_cfg is not None
                else DualPoolConfig.small_16g()
            )
            backend = DualPoolMooncakeBackend(dual_cfg)
        return cls(
            worker,
            backend=backend,
            transport=transport,
            cp_all_reduce_min=cp_all_reduce_min,
            auto_init=auto_init,
        )

    @staticmethod
    def participate_collective_fallback(
        action: str,
        *,
        cp_group: Any = None,
        cp_size: int | None = None,
        worker: Any = None,
        expected_len: int = 1,
        cp_all_reduce_min: Callable[[list[int], Any], list[int]] | None = None,
    ) -> None:
        """Participate in CP CPU Gloo ``all_reduce(MIN)`` with zeros after failure.

        Matches ``0002-worker-py.patch``: when a slave rank fails to initialize
        or raises inside ``kv_ext_call``, invoking this helper prevents healthy
        ranks from hanging on the CP collective barrier.
        """
        if action not in COLLECTIVE_ACTIONS:
            return
        if worker is not None:
            _, w_cp_size, w_cp_group = _resolve_cp_info(worker)
            cp_size = w_cp_size if cp_size is None else cp_size
            cp_group = w_cp_group if cp_group is None else cp_group
        elif cp_group is None:
            # Best-effort lookup when invoked as participate_collective_fallback(action)
            # from 0002-worker-py.patch without a worker reference.
            try:
                from deepinfer.model_executor.parallel_utils.parallel_state import PG

                pg_cp_size = int(getattr(PG, "cp_size", 1) or 1)
                pg_cp_group = getattr(PG, "cpu_cp_group", None)
                if pg_cp_size > 1 and pg_cp_group is not None:
                    cp_size = pg_cp_size if cp_size is None else cp_size
                    cp_group = pg_cp_group
            except Exception:
                pass
        if (cp_size or 1) <= 1 or cp_group is None:
            return
        reducer = cp_all_reduce_min or _default_cpu_all_reduce_min
        try:
            reducer([0] * max(1, int(expected_len)), cp_group)
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.warning(
                "[WorkerKVAgent] participate_collective_fallback(%s) error: %s",
                action,
                exc,
            )

    def _get_cache_tensors(self) -> tuple[Any, Any]:
        ce = getattr(self.worker, "cache_engine", None)
        if ce is None:
            return None, None
        return getattr(ce, "gpu_blocks", None), getattr(ce, "gpu_states", None)

    def __call__(self, action: str, **kwargs: Any) -> dict[str, Any]:
        return self.handle(action, **kwargs)

    def handle_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Alias invoked by ``0002-worker-py.patch`` (``agent.handle_action``)."""
        return self.handle(action, **kwargs)

    def handle(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Dispatch a ``kv_ext_call`` action."""
        if action == "init":
            return self._handle_init()
        if action == "info":
            return self._handle_info()
        if action == "exists":
            return self._handle_exists(**kwargs)
        if action == "load":
            return self._handle_load(**kwargs)
        if action == "store":
            return self._handle_store(**kwargs)
        if action == "stats":
            return self._handle_stats()
        if action in ("close", "shutdown"):
            return self._handle_close()
        raise ValueError(f"unsupported WorkerKVAgent action: {action!r}")

    def _handle_init(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"ok": False, "error": "agent_closed"}
            if self._initialized:
                return {"ok": True, "ready": self.backend.ready}
            self.backend.connect()
            reg_ok = self.transport.register(self.backend)
            if not reg_ok:
                return {"ok": False, "error": "register_buffer_failed"}
            self._initialized = True
            return {"ok": True, "ready": self.backend.ready}

    def _handle_info(self) -> dict[str, Any]:
        gpu_blocks, gpu_states = self._get_cache_tensors()
        blk_ptr = _tensor_data_ptr(gpu_blocks)
        st_ptr = _tensor_data_ptr(gpu_states)
        dtype = str(getattr(gpu_blocks, "dtype", "")) if gpu_blocks is not None else ""
        return {
            "ok": True,
            "ready": self._initialized and self.backend.ready,
            "protocol": self.backend.config.block.protocol,
            "block_shape": _tensor_shape(gpu_blocks),
            "block_nbytes": _tensor_row_nbytes(gpu_blocks),
            "state_shape": _tensor_shape(gpu_states),
            "state_nbytes": _tensor_row_nbytes(gpu_states),
            "has_state": gpu_states is not None,
            "dtype": dtype,
            "cp_rank": self._cp_rank,
            "cp_size": self._cp_size,
            "tp_size": int(getattr(self.worker, "tp_size", 1) or 1),
            "dp_rank": int(getattr(self.worker, "dp_rank", 0) or 0),
            "blocks_aligned_2mib": is_2mib_aligned(blk_ptr),
            "states_aligned_2mib": is_2mib_aligned(st_ptr),
        }

    def _cp_reduce_flags(self, flags: list[int]) -> list[int]:
        if self._cp_size <= 1 or self._cp_group is None:
            return flags
        return self._all_reduce_min(flags, self._cp_group)

    def _handle_exists(
        self,
        *,
        kv_keys: Sequence[str] = (),
        state_keys: Sequence[str] = (),
        require_state: bool = False,
    ) -> dict[str, Any]:
        self._counters["exists_calls"] += 1
        kv_list = list(kv_keys)
        st_list = list(state_keys) if require_state else []
        try:
            kv_ex, st_ex = self.backend.batch_exists_dual(kv_list, st_list)
            ok = 1
        except Exception as exc:
            logger.warning("[WorkerKVAgent] exists error: %s", exc)
            kv_ex = [0] * len(kv_list)
            st_ex = [0] * len(st_list)
            ok = 0

        if self._cp_size > 1 and self._cp_group is not None:
            combined = [ok] + kv_ex + st_ex
            reduced = self._cp_reduce_flags(combined)
            ok = reduced[0]
            kv_ex = reduced[1 : 1 + len(kv_list)]
            st_ex = reduced[1 + len(kv_list) :]

        return {
            "ok": bool(ok),
            "kv_exists": kv_ex,
            "state_exists": st_ex,
        }

    def _handle_load(
        self,
        *,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        state_slot: int | None = None,
        state_key: str | None = None,
    ) -> dict[str, Any]:
        self._counters["load_calls"] += 1
        if len(block_ids) != len(kv_keys):
            raise ValueError("block_ids and kv_keys must have equal length")

        gpu_blocks, gpu_states = self._get_cache_tensors()
        local_ok = False
        loaded_blocks = 0
        loaded_state = False
        try:
            if not self._initialized:
                init_res = self._handle_init()
                if not init_res.get("ok"):
                    raise RuntimeError("WorkerKVAgent not initialized")
            local_ok, loaded_blocks, loaded_state = self.transport.load(
                self.backend,
                gpu_blocks=gpu_blocks,
                block_ids=block_ids,
                kv_keys=kv_keys,
                gpu_states=gpu_states,
                state_slot=state_slot,
                state_key=state_key,
            )
        except Exception as exc:
            logger.warning("[WorkerKVAgent] load error on cp_rank=%d: %s", self._cp_rank, exc)
            local_ok = False
            loaded_blocks = 0
            loaded_state = False

        global_ok = bool(self._cp_reduce_flags([1 if local_ok else 0])[0])
        if global_ok:
            self._counters["load_blocks"] += loaded_blocks
        else:
            self._counters["load_errors"] += 1
        return {
            "ok": global_ok,
            "loaded_blocks": loaded_blocks if global_ok else 0,
            "loaded_state": loaded_state if global_ok else False,
        }

    def _handle_store(
        self,
        *,
        block_ids: Sequence[int],
        kv_keys: Sequence[str],
        state_slot: int | None = None,
        state_key: str | None = None,
        on_hbm_copied: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        self._counters["store_calls"] += 1
        if len(block_ids) != len(kv_keys):
            raise ValueError("block_ids and kv_keys must have equal length")

        gpu_blocks, gpu_states = self._get_cache_tensors()
        hbm_cb_called = False

        def _once_cb() -> None:
            nonlocal hbm_cb_called
            if not hbm_cb_called:
                hbm_cb_called = True
                if on_hbm_copied is not None:
                    on_hbm_copied()

        try:
            if not self._initialized:
                init_res = self._handle_init()
                if not init_res.get("ok"):
                    raise RuntimeError("WorkerKVAgent not initialized")
            ok, stored_blocks, stored_state = self.transport.store(
                self.backend,
                gpu_blocks=gpu_blocks,
                block_ids=block_ids,
                kv_keys=kv_keys,
                gpu_states=gpu_states,
                state_slot=state_slot,
                state_key=state_key,
                on_hbm_copied=_once_cb,
            )
        except Exception as exc:
            logger.warning("[WorkerKVAgent] store error on cp_rank=%d: %s", self._cp_rank, exc)
            _once_cb()
            self._counters["store_errors"] += 1
            return {"ok": False, "stored_blocks": 0, "stored_state": False}

        if ok:
            self._counters["store_blocks"] += stored_blocks
        else:
            self._counters["store_errors"] += 1
        return {
            "ok": ok,
            "stored_blocks": stored_blocks,
            "stored_state": stored_state,
        }

    def _handle_stats(self) -> dict[str, Any]:
        return {
            "ok": True,
            "agent": dict(self._counters),
            "transport": self.transport.stats(),
            "pools": self.backend.stats(),
        }

    def _handle_close(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"ok": True}
            self._closed = True
            self._initialized = False
        try:
            self.transport.unregister(self.backend)
        finally:
            try:
                self.transport.close()
            finally:
                self.backend.close()
        return {"ok": True}


def participate_collective_fallback(action: str, **kwargs: Any) -> None:
    """Module-level fallback matching ``0002-worker-py.patch``."""
    WorkerKVAgent.participate_collective_fallback(action, **kwargs)

