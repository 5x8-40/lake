# SPDX-License-Identifier: Apache-2.0
"""Shared pytest fixtures and in-memory Mooncake / Worker mocks (pure CPU)."""

from __future__ import annotations

import ctypes
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

_ADAPTER_ROOT = Path(__file__).resolve().parents[1]
_OVERLAY_ROOT = _ADAPTER_ROOT / "overlay"
_SCRIPTS_ROOT = _ADAPTER_ROOT / "scripts"

for _p in (str(_OVERLAY_ROOT), str(_SCRIPTS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class FakeMooncakeStore:
    """In-memory mock of ``mooncake.store.MooncakeDistributedStore``.

    Copies real bytes from/to raw buffer pointers via ``ctypes`` so
    ``HostStagingPool`` + ``batch_put_from`` / ``batch_get_into`` exercise
    actual memory movement and bit-exact verification on CPU.
    """

    def __init__(
        self,
        *,
        setup_rc: int = 0,
        register_rc: int = 0,
        register_raises: Exception | None = None,
        put_batch_style: str = "int",
        put_rc: int = 0,
        exists_override: list[int] | None = None,
        fail_get: bool = False,
    ) -> None:
        self.setup_rc = setup_rc
        self.register_rc = register_rc
        self.register_raises = register_raises
        self.put_batch_style = put_batch_style
        self.put_rc = put_rc
        self.exists_override = exists_override
        self.fail_get = fail_get

        self.setup_calls: list[tuple[Any, ...]] = []
        self.registered: dict[int, int] = {}
        self.unregistered: list[int] = []
        self.data: dict[str, bytes] = {}
        self.closed = False
        self._lock = threading.Lock()

    def setup(
        self,
        local_hostname: str,
        metadata_server: str,
        global_segment_size: int,
        local_buffer_size: int,
        protocol: str,
        device_name: str,
        master_server_address: str,
    ) -> int:
        self.setup_calls.append(
            (
                local_hostname,
                metadata_server,
                global_segment_size,
                local_buffer_size,
                protocol,
                device_name,
                master_server_address,
            )
        )
        return self.setup_rc

    def register_buffer(self, ptr: int, size: int) -> int:
        if self.register_raises is not None:
            raise self.register_raises
        if self.register_rc != 0:
            return self.register_rc
        with self._lock:
            self.registered[ptr] = size
        return 0

    def unregister_buffer(self, ptr: int) -> int:
        with self._lock:
            self.registered.pop(ptr, None)
            self.unregistered.append(ptr)
        return 0

    def _check_ptr_registered(self, ptr: int, size: int) -> bool:
        for base, cap in self.registered.items():
            if base <= ptr and ptr + size <= base + cap:
                return True
        return False

    def batch_is_exist(self, keys: list[str]) -> list[int]:
        if self.exists_override is not None:
            return list(self.exists_override)
        with self._lock:
            return [1 if k in self.data else 0 for k in keys]

    def put_batch(self, keys: list[str], values: list[bytes | bytearray | memoryview]) -> Any:
        if self.put_rc != 0:
            if self.put_batch_style == "list":
                return [0] * (len(keys) - 1) + [self.put_rc] if keys else []
            return self.put_rc
        with self._lock:
            for k, v in zip(keys, values):
                self.data[k] = bytes(v)
        if self.put_batch_style == "list":
            return [0] * len(keys)
        return 0

    def batch_put_from(self, keys: list[str], ptrs: list[int], sizes: list[int]) -> Any:
        if self.put_rc != 0:
            return [self.put_rc] * len(keys) if self.put_batch_style == "list" else self.put_rc
        with self._lock:
            for k, ptr, sz in zip(keys, ptrs, sizes):
                if not self._check_ptr_registered(ptr, sz):
                    return -12  # NOT_REGISTERED
                self.data[k] = ctypes.string_at(ptr, sz)
        return [0] * len(keys) if self.put_batch_style == "list" else 0

    def batch_get_into(self, keys: list[str], ptrs: list[int], sizes: list[int]) -> list[int]:
        if self.fail_get:
            return [-900] * len(keys)
        out: list[int] = []
        with self._lock:
            for k, ptr, sz in zip(keys, ptrs, sizes):
                if not self._check_ptr_registered(ptr, sz):
                    out.append(-12)
                    continue
                payload = self.data.get(k)
                if payload is None:
                    out.append(-704)
                    continue
                if len(payload) > sz:
                    out.append(-10)
                    continue
                ctypes.memmove(ptr, payload, len(payload))
                out.append(len(payload))
        return out

    def evict_all(self) -> None:
        with self._lock:
            self.data.clear()

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_store_pair() -> tuple[FakeMooncakeStore, FakeMooncakeStore]:
    return FakeMooncakeStore(), FakeMooncakeStore()
