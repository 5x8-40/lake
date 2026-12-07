"""DeepInfer Phase 1B 单测：MooncakeStorageBackend、双池隔离、故障降级与脚本校验。

完全离线、无 NPU、无 mooncake wheel 依赖，可在 CPU CI 中直接运行。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from kvcm.engines.deepinfer.mooncake_backend import (
    STORAGE_MEDIA_DRAM,
    STORAGE_MEDIA_NOF_SSD,
    WORKER_GLOBAL_SEGMENT_SIZE,
    DualMooncakeConfig,
    DualMooncakeStorage,
    MooncakeClientOptions,
    MooncakeConnectionError,
    MooncakeDependencyError,
    MooncakeErrorCode,
    MooncakePoolFullError,
    MooncakeSizeMismatchError,
    MooncakeStorageBackend,
    MooncakeStorageError,
    MooncakeTimeoutError,
    MooncakeTransferError,
    MooncakeUnsupportedFeatureError,
)
from kvcm.engines.deepinfer.store import (
    DeepInferConfig,
    MooncakePoolConfig,
    StorageBackend,
)

_KVCM_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_DIR = _KVCM_ROOT / "kvcm" / "engines" / "deepinfer" / "scripts"


# ---------------------------------------------------------------------------
# Fake native Mooncake Store 与 Fake StoreClient
# ---------------------------------------------------------------------------


class _FakeBufferHandle:
    """模拟 Mooncake get_buffer 返回的可释放 buffer 协议对象。"""

    def __init__(self, data: bytes) -> None:
        self._buf = bytearray(data)
        self.closed = False

    def __buffer__(self, flags: int) -> memoryview:
        return memoryview(self._buf)

    def close(self) -> None:
        self.closed = True


class FakeNativeStore:
    """内存仿真的 MooncakeDistributedStore，支持错误码注入、延迟与宕机模拟。"""

    def __init__(
        self,
        *,
        use_get_buffer: bool = True,
        capacity_bytes: int | None = None,
        support_remove_force: bool = True,
        only_batch_remove: bool = False,
    ) -> None:
        self.alive = True
        self.capacity_bytes = capacity_bytes
        self.put_rc_override: int | None = None
        self.get_empty_override: bool = False
        self.get_size_rc_override: int | None = None
        self.exists_rc_override: int | None = None
        self.remove_rc_override: int | None = None
        self.delay_s: float = 0.0
        self.gate_event: threading.Event | None = None
        self.entered_event: threading.Event | None = None

        self._lock = threading.Lock()
        self._data: dict[str, bytes] = {}
        self._used = 0
        self.put_configs: list[Any] = []
        self.last_force_flags: list[bool] = []
        self.created_handles: list[_FakeBufferHandle] = []
        self.call_count = 0

        if not use_get_buffer:
            self.get_buffer = None  # type: ignore[assignment]
        if not support_remove_force:
            self.remove = self._remove_legacy_1arg  # type: ignore[assignment]
        if only_batch_remove:
            self.remove = None  # type: ignore[assignment]

    def _maybe_block(self) -> None:
        if self.entered_event is not None:
            self.entered_event.set()
        if self.gate_event is not None:
            self.gate_event.wait(timeout=5.0)
        if self.delay_s > 0:
            threading.Event().wait(self.delay_s)

    def put(self, key: str, value: bytes, config: Any = None) -> int:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            self.put_configs.append(config)
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            if self.put_rc_override is not None:
                return self.put_rc_override
            if key in self._data:
                return int(MooncakeErrorCode.OBJECT_ALREADY_EXISTS)
            raw = bytes(value)
            if self.capacity_bytes is not None and self._used + len(raw) > self.capacity_bytes:
                return int(MooncakeErrorCode.NO_AVAILABLE_HANDLE)
            self._data[key] = raw
            self._used += len(raw)
            return 0

    def get_buffer(self, key: str) -> _FakeBufferHandle | None:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            if not self.alive or self.get_empty_override:
                return None
            val = self._data.get(key)
            if val is None:
                return None
            handle = _FakeBufferHandle(val)
            self.created_handles.append(handle)
            return handle

    def get(self, key: str) -> bytes:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            if not self.alive or self.get_empty_override:
                return b""
            return self._data.get(key, b"")

    def get_size(self, key: str) -> int:
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            if self.get_size_rc_override is not None:
                return self.get_size_rc_override
            val = self._data.get(key)
            if val is None:
                return int(MooncakeErrorCode.OBJECT_NOT_FOUND)
            return len(val)

    def is_exist(self, key: str) -> int:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            if self.exists_rc_override is not None:
                return self.exists_rc_override
            return 1 if key in self._data else 0

    def remove(self, key: str, force: bool = False) -> int:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            self.last_force_flags.append(force)
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            if self.remove_rc_override is not None:
                return self.remove_rc_override
            val = self._data.pop(key, None)
            if val is None:
                return int(MooncakeErrorCode.OBJECT_NOT_FOUND)
            self._used -= len(val)
            return 0

    def _remove_legacy_1arg(self, key: str) -> int:
        return FakeNativeStore.remove(self, key, force=False)

    def batch_remove(self, keys: list[str], force: bool = False) -> list[int]:
        self.call_count += 1
        self._maybe_block()
        with self._lock:
            self.last_force_flags.append(force)
            if not self.alive:
                return [int(MooncakeErrorCode.RPC_FAIL)] * len(keys)
            out: list[int] = []
            for k in keys:
                if self.remove_rc_override is not None:
                    out.append(self.remove_rc_override)
                    continue
                val = self._data.pop(k, None)
                if val is None:
                    out.append(int(MooncakeErrorCode.OBJECT_NOT_FOUND))
                else:
                    self._used -= len(val)
                    out.append(0)
            return out

    def health_check(self) -> int:
        return 0 if self.alive else 2


class FakeStoreClient:
    """模拟 ``kvcm.backends.mooncake.client.StoreClient`` 的轻量连接封装。"""

    def __init__(self, native: FakeNativeStore, *, fail_connect: Exception | None = None) -> None:
        self.native = native
        self.fail_connect = fail_connect
        self.connect_calls: list[dict[str, Any]] = []
        self.close_calls = 0
        self._connected = False

    def connect(self, **kwargs: Any) -> None:
        self.connect_calls.append(dict(kwargs))
        if self.fail_connect is not None:
            raise self.fail_connect
        if not self.native.alive:
            raise RuntimeError(
                f"store setup failed rc={int(MooncakeErrorCode.RPC_FAIL)} "
                f"master={kwargs.get('master_server_address')}"
            )
        self._connected = True

    def close(self) -> None:
        self.close_calls += 1
        self._connected = False

    def _s(self) -> FakeNativeStore:
        if not self._connected:
            raise RuntimeError("not connected")
        return self.native


def _make_dual_pools(
    block_master: str = "127.0.0.1:50151",
    swa_master: str = "127.0.0.1:50251",
    block_meta: str = "P2PHANDSHAKE",
    swa_meta: str = "P2PHANDSHAKE",
) -> DeepInferConfig:
    return DeepInferConfig(
        block=MooncakePoolConfig(
            master_address=block_master,
            segment_bytes=16 * 1024**3,
            metadata_server=block_meta,
        ),
        swa=MooncakePoolConfig(
            master_address=swa_master,
            segment_bytes=2 * 1024**3,
            metadata_server=swa_meta,
        ),
    )


# ---------------------------------------------------------------------------
# 1. 延迟导入与依赖隔离
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_lazy_import_loads_no_mooncake_torch_or_kvcm_runtime() -> None:
    """导入 mooncake_backend 不得拉入 mooncake/torch/daemon/ledger/ops/backends。"""
    code = """
import sys
import kvcm.engines.deepinfer.mooncake_backend as mb
assert hasattr(mb, "MooncakeStorageBackend")
forbidden = [
    m for m in sys.modules
    if m == "mooncake" or m.startswith("mooncake.")
    or m == "torch" or m.startswith("torch.") or m == "torch_npu"
    or m.startswith("kvcm.daemon")
    or m.startswith("kvcm.ledger")
    or m.startswith("kvcm.ops")
    or m.startswith("kvcm.backends")
]
assert not forbidden, f"unexpected eager imports: {forbidden}"
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_KVCM_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.smoke
def test_missing_mooncake_wheel_raises_dependency_error_only_at_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 mooncake 原生库时可构造 backend；仅在 connect 时抛出 MooncakeDependencyError。"""
    monkeypatch.setitem(sys.modules, "mooncake", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mooncake.store", None)  # type: ignore[arg-type]

    cfg = MooncakePoolConfig(master_address="127.0.0.1:50151")
    backend = MooncakeStorageBackend(cfg, MooncakeClientOptions(pool_name="block"))
    assert isinstance(backend, StorageBackend)
    assert backend.is_connected is False

    with pytest.raises(MooncakeDependencyError) as exc_info:
        backend.connect()
    assert exc_info.value.pool == "block"
    assert exc_info.value.operation == "connect"
    assert backend.is_connected is False
    assert backend.is_degraded is True
    backend.close()


# ---------------------------------------------------------------------------
# 2. 参数校验、双池隔离校验、global_segment_size >= 0 与 NoF SSD 介质策略
# ---------------------------------------------------------------------------


@pytest.mark.smoke
@pytest.mark.parametrize(
    "kwargs",
    [
        {"pool_name": ""},
        {"pool_name": " block "},
        {"local_hostname": ""},
        {"local_hostname": " 127.0.0.1"},
        {"protocol": "invalid_proto"},
        {"device_name": " mlx5_0 "},
        {"ascend_device": -1},
        {"ascend_device": True},
        {"global_segment_size": -1},
        {"global_segment_size": -4096},
        {"global_segment_size": True},
        {"global_segment_size": False},
        {"local_buffer_size": 0},
        {"local_buffer_size": False},
        {"storage_media": "nvme"},
        {"storage_media": "dram", "nof_replica_num": 1},
        {"storage_media": "dram", "replica_num": 0},
        {"storage_media": "nof_ssd", "nof_replica_num": 0},
        {"storage_media": "nof_ssd", "replica_num": -1},
        {"replica_num": True},
        {"nof_replica_num": True},
        {"fallback_to_dram_if_nof_unsupported": "yes"},  # type: ignore[dict-item]
        {"operation_timeout_s": 0},
        {"operation_timeout_s": -1.0},
        {"connect_timeout_s": 0},
        {"close_drain_timeout_s": -0.5},
        {"max_inflight": 0},
        {"max_inflight": True},
        {"reconnect_backoff_s": -1.0},
        {"degrade_on_error": 1},  # type: ignore[dict-item]
        {"ignore_existing": "yes"},  # type: ignore[dict-item]
    ],
)
def test_client_options_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        MooncakeClientOptions(**kwargs)


@pytest.mark.smoke
def test_dual_config_rejects_master_metadata_port_admin_and_swa_nof_collisions() -> None:
    # 规范化后等价的 Master 地址冲突
    with pytest.raises(ValueError, match="different master addresses"):
        DualMooncakeConfig(
            pools=_make_dual_pools("HostA:50151", "hosta:50151"),
        )

    # 非 P2PHANDSHAKE 时复用同一集中 metadata server 拒绝
    with pytest.raises(ValueError, match="isolated metadata_server"):
        DualMooncakeConfig(
            pools=_make_dual_pools(
                block_meta="http://127.0.0.1:8080/metadata",
                swa_meta="http://127.0.0.1:8080/metadata/",
            ),
        )

    # 不同集中 metadata server 实例/命名空间允许
    ok_meta = DualMooncakeConfig(
        pools=_make_dual_pools(
            block_meta="http://127.0.0.1:8180/metadata",
            swa_meta="http://127.0.0.1:8280/metadata",
        ),
    )
    assert ok_meta.pools.block.metadata_server != ok_meta.pools.swa.metadata_server

    # 显式本地 TE 端口冲突拒绝
    with pytest.raises(ValueError, match="explicit local_hostname port"):
        DualMooncakeConfig(
            pools=_make_dual_pools(),
            block_options=MooncakeClientOptions(pool_name="block", local_hostname="127.0.0.1:18111"),
            swa_options=MooncakeClientOptions(pool_name="swa", local_hostname="127.0.0.1:18111"),
        )

    # Admin/Metrics URL 冲突拒绝
    with pytest.raises(ValueError, match="admin/metrics URLs"):
        DualMooncakeConfig(
            pools=_make_dual_pools(),
            block_admin_url="http://127.0.0.1:9103/",
            swa_admin_url="http://127.0.0.1:9103",
        )

    # SWA 池必须保持 DRAM 介质，拒绝配成 nof_ssd；block 池允许配成 nof_ssd
    with pytest.raises(ValueError, match="SWA pool must use storage_media='dram'"):
        DualMooncakeConfig(
            pools=_make_dual_pools(),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                storage_media=STORAGE_MEDIA_NOF_SSD,
            ),
        )

    ok_nof = DualMooncakeConfig(
        pools=_make_dual_pools(),
        block_options=MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
        ),
        swa_options=MooncakeClientOptions(
            pool_name="swa",
            storage_media=STORAGE_MEDIA_DRAM,
        ),
    )
    assert ok_nof.block_options.effective_replica_num == 0
    assert ok_nof.block_options.effective_nof_replica_num == 1
    assert ok_nof.swa_options.effective_replica_num == 1
    assert ok_nof.swa_options.effective_nof_replica_num == 0


@pytest.mark.smoke
@pytest.mark.parametrize("worker_segment_size", [0, 64 * 1024 * 1024])
def test_worker_global_segment_size_zero_and_positive(worker_segment_size: int) -> None:
    """默认 0（纯客户端，不受 PoolConfig.segment_bytes 影响），同时允许显式配置任意正数。"""
    native = FakeNativeStore()
    client = FakeStoreClient(native)
    pool_cfg = MooncakePoolConfig(
        master_address="10.0.0.1:50151",
        segment_bytes=64 * 1024**3,
        metadata_server="http://10.0.0.1:8180/metadata",
    )
    opts = MooncakeClientOptions(
        pool_name="block",
        local_hostname="10.0.0.2:18111",
        protocol="rdma",
        device_name="mlx5_0",
        global_segment_size=worker_segment_size,
        local_buffer_size=128 * 1024 * 1024,
    )
    if worker_segment_size == 0:
        assert opts.global_segment_size == WORKER_GLOBAL_SEGMENT_SIZE
    backend = MooncakeStorageBackend(pool_cfg, opts, client_factory=lambda: client)
    with backend:
        assert len(client.connect_calls) == 1
        call = client.connect_calls[0]
        assert call["global_segment_size"] == worker_segment_size
        assert call["master_server_address"] == "10.0.0.1:50151"
        assert call["metadata_server"] == "http://10.0.0.1:8180/metadata"
        assert call["local_hostname"] == "10.0.0.2:18111"
        assert call["protocol"] == "rdma"
        assert call["device_name"] == "mlx5_0"
        assert call["local_buffer_size"] == 128 * 1024 * 1024
        assert backend.stats().global_segment_size == worker_segment_size
    assert client.close_calls == 1


@pytest.mark.smoke
def test_nof_ssd_replicate_config_and_dram_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """支持 nof_replica_num 的 SDK：block NoF 模式设为 (0, 1)，DRAM 模式设为 (1, 0)。"""

    class _FakeNoFReplicateConfig:
        def __init__(self) -> None:
            self.replica_num = 1
            self.nof_replica_num = 0

    mod = types.ModuleType("mooncake.store")
    mod.ReplicateConfig = _FakeNoFReplicateConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", types.ModuleType("mooncake"))
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)

    block_native = FakeNativeStore()
    swa_native = FakeNativeStore()
    dual = DualMooncakeStorage.from_deepinfer_config(
        _make_dual_pools(),
        block_options=MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
        ),
        swa_options=MooncakeClientOptions(
            pool_name="swa",
            storage_media=STORAGE_MEDIA_DRAM,
        ),
        block_client_factory=lambda: FakeStoreClient(block_native),
        swa_client_factory=lambda: FakeStoreClient(swa_native),
    )

    with dual:
        dual.block.put("blk-nof-1", memoryview(b"NOF_PAYLOAD"))
        dual.swa.put("swa-dram-1", memoryview(b"DRAM_PAYLOAD"))

        assert len(block_native.put_configs) == 1
        blk_cfg = block_native.put_configs[0]
        assert isinstance(blk_cfg, _FakeNoFReplicateConfig)
        assert blk_cfg.replica_num == 0
        assert blk_cfg.nof_replica_num == 1

        assert len(swa_native.put_configs) == 1
        swa_cfg = swa_native.put_configs[0]
        assert isinstance(swa_cfg, _FakeNoFReplicateConfig)
        assert swa_cfg.replica_num == 1
        assert swa_cfg.nof_replica_num == 0

        assert dual.block.stats().storage_media == STORAGE_MEDIA_NOF_SSD
        assert dual.block.stats().nof_fallback_puts == 0
        assert dual.swa.stats().storage_media == STORAGE_MEDIA_DRAM


@pytest.mark.smoke
def test_nof_ssd_when_sdk_lacks_nof_replica_num(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK ReplicateConfig 缺少 nof_replica_num 时的三种行为：严格报错、受控降级 DRAM、容错降级。"""

    class _LegacyReplicateConfig:
        __slots__ = ("replica_num",)

        def __init__(self) -> None:
            self.replica_num = 1

    mod = types.ModuleType("mooncake.store")
    mod.ReplicateConfig = _LegacyReplicateConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", types.ModuleType("mooncake"))
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)

    pool_cfg = MooncakePoolConfig(master_address="127.0.0.1:50151")

    # 1) 默认严格模式：抛出 MooncakeUnsupportedFeatureError，给出清晰报错提示 -DUSE_NOF=ON
    native_strict = FakeNativeStore()
    strict_backend = MooncakeStorageBackend(
        pool_cfg,
        MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
            fallback_to_dram_if_nof_unsupported=False,
            degrade_on_error=False,
        ),
        client_factory=lambda: FakeStoreClient(native_strict),
    )
    with strict_backend:
        with pytest.raises(MooncakeUnsupportedFeatureError) as exc_info:
            strict_backend.put("k-nof", memoryview(b"abc"))
        assert "nof_replica_num" in str(exc_info.value)
        assert "USE_NOF=ON" in str(exc_info.value)
        assert native_strict.put_configs == []

    # 2) 受控降级回 DRAM 模式：fallback_to_dram_if_nof_unsupported=True -> replica_num=1 并计数
    native_fb = FakeNativeStore()
    fb_backend = MooncakeStorageBackend(
        pool_cfg,
        MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
            fallback_to_dram_if_nof_unsupported=True,
            degrade_on_error=False,
        ),
        client_factory=lambda: FakeStoreClient(native_fb),
    )
    with fb_backend:
        fb_backend.put("k-fb", memoryview(b"fallback-bytes"))
        assert len(native_fb.put_configs) == 1
        assert isinstance(native_fb.put_configs[0], _LegacyReplicateConfig)
        assert native_fb.put_configs[0].replica_num == 1
        assert fb_backend.stats().nof_fallback_puts == 1
        out = bytearray(14)
        assert fb_backend.get_into("k-fb", memoryview(out)) is True
        assert bytes(out) == b"fallback-bytes"

    # 3) degrade_on_error=True（未开 DRAM 回退）：作为可降级错误被吸收，不崩溃调用方
    native_deg = FakeNativeStore()
    deg_backend = MooncakeStorageBackend(
        pool_cfg,
        MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
            fallback_to_dram_if_nof_unsupported=False,
            degrade_on_error=True,
        ),
        client_factory=lambda: FakeStoreClient(native_deg),
    )
    with deg_backend:
        deg_backend.put("k-deg", memoryview(b"ignored"))
        assert deg_backend.stats().degraded_ops == 1
        assert deg_backend.stats().put_errors == 1
        # 不应误把整个池标记为断连短路，读路径仍可工作
        assert deg_backend.is_degraded is False


@pytest.mark.smoke
def test_nof_ssd_when_mooncake_store_module_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mooncake.store 不可导入时：NoF 模式严格报错，开启 fallback_to_dram 时受控放行。"""
    monkeypatch.setitem(sys.modules, "mooncake", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mooncake.store", None)  # type: ignore[arg-type]
    pool_cfg = MooncakePoolConfig(master_address="127.0.0.1:50151")

    native = FakeNativeStore()
    strict = MooncakeStorageBackend(
        pool_cfg,
        MooncakeClientOptions(pool_name="block", storage_media=STORAGE_MEDIA_NOF_SSD),
        client_factory=lambda: FakeStoreClient(native),
    )
    with strict:
        with pytest.raises(MooncakeUnsupportedFeatureError):
            strict.put("k-missing-sdk", memoryview(b"abc"))

    fb = MooncakeStorageBackend(
        pool_cfg,
        MooncakeClientOptions(
            pool_name="block",
            storage_media=STORAGE_MEDIA_NOF_SSD,
            fallback_to_dram_if_nof_unsupported=True,
        ),
        client_factory=lambda: FakeStoreClient(native),
    )
    with fb:
        fb.put("k-missing-sdk-fb", memoryview(b"abc"))
        assert fb.stats().nof_fallback_puts == 1
        assert native.put_configs[-1] is None


@pytest.mark.smoke
def test_key_and_buffer_input_validation() -> None:
    native = FakeNativeStore()
    backend = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        client_factory=lambda: FakeStoreClient(native),
    )
    backend.connect()
    try:
        # 非法 key
        for bad_key in ("", "bad\x00key", None, 123):
            with pytest.raises(ValueError):
                backend.exists(bad_key)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                backend.put(bad_key, memoryview(b"abc"))  # type: ignore[arg-type]

        # 非连续 source / 空 source
        non_contig = memoryview(bytearray(b"abcdef"))[::2]
        with pytest.raises(ValueError, match="C-contiguous"):
            backend.put("k1", non_contig)
        with pytest.raises(ValueError, match="non-empty"):
            backend.put("k1", memoryview(b""))

        # 非法 target：只读、非连续、非 memoryview、空
        with pytest.raises(ValueError, match="writable"):
            backend.get_into("k1", memoryview(b"1234"))
        with pytest.raises(ValueError, match="C-contiguous"):
            backend.get_into("k1", memoryview(bytearray(8))[::2])
        with pytest.raises(TypeError, match="memoryview"):
            backend.get_into("k1", bytearray(8))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-empty"):
            backend.get_into("k1", memoryview(bytearray(0)))
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# 3. 正常 put / get_into / exists / delete 与边界语义
# ---------------------------------------------------------------------------


@pytest.mark.smoke
@pytest.mark.parametrize("use_get_buffer", [True, False])
def test_crud_roundtrip_miss_size_mismatch_and_delete(use_get_buffer: bool) -> None:
    native = FakeNativeStore(use_get_buffer=use_get_buffer)
    backend = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(pool_name="block"),
        client_factory=lambda: FakeStoreClient(native),
    )
    with backend:
        key = "deepinfer/v1/shared/v4.1/layout-1/block/rank0/blk-0001"
        payload = bytes(range(256)) * 16  # 4 KiB

        assert backend.exists(key) is False

        # 写入并读取
        backend.put(key, memoryview(payload))
        assert backend.exists(key) is True

        dst = bytearray(len(payload))
        assert backend.get_into(key, memoryview(dst)) is True
        assert bytes(dst) == payload
        if use_get_buffer:
            assert all(h.closed for h in native.created_handles)

        # 明确 miss 返回 False 且不修改目标 buffer
        miss_buf = bytearray(b"\xcc" * 64)
        assert backend.get_into("deepinfer/v1/absent", memoryview(miss_buf)) is False
        assert miss_buf == bytearray(b"\xcc" * 64)

        # 长度不符抛 MooncakeSizeMismatchError 且不触碰目标 buffer
        short_buf = bytearray(b"\x99" * 128)
        with pytest.raises(MooncakeSizeMismatchError) as exc_info:
            backend.get_into(key, memoryview(short_buf))
        assert exc_info.value.key == key
        assert short_buf == bytearray(b"\x99" * 128)

        # 删除与重复删除
        assert backend.delete(key, force=True) is True
        assert native.last_force_flags[-1] is True
        assert backend.exists(key) is False
        assert backend.delete(key) is False

        st = backend.stats()
        assert st.puts == 1
        assert st.get_hits == 1
        assert st.get_misses == 1
        assert st.get_errors == 1
        assert st.deletes == 2


@pytest.mark.smoke
def test_put_duplicate_key_and_replicate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeReplicateConfig:
        def __init__(self) -> None:
            self.replica_num = 0

    mod = types.ModuleType("mooncake.store")
    mod.ReplicateConfig = _FakeReplicateConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", types.ModuleType("mooncake"))
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)

    native = FakeNativeStore()
    strict = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(pool_name="block", ignore_existing=False),
        client_factory=lambda: FakeStoreClient(native),
    )
    with strict:
        strict.put("dup-key", memoryview(b"hello"))
        assert len(native.put_configs) == 1
        assert isinstance(native.put_configs[0], _FakeReplicateConfig)
        assert native.put_configs[0].replica_num == 1

        with pytest.raises(MooncakeStorageError) as exc_info:
            strict.put("dup-key", memoryview(b"hello"))
        assert exc_info.value.error_code == int(MooncakeErrorCode.OBJECT_ALREADY_EXISTS)

    idempotent = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(pool_name="block", ignore_existing=True),
        client_factory=lambda: FakeStoreClient(native),
    )
    with idempotent:
        idempotent.put("dup-key", memoryview(b"hello"))


@pytest.mark.smoke
def test_delete_fallbacks_for_legacy_remove_and_batch_remove_only() -> None:
    # 1) 旧版 remove(key) 不接受 force，带 force=True 时回退到 batch_remove
    legacy_native = FakeNativeStore(support_remove_force=False)
    b1 = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        client_factory=lambda: FakeStoreClient(legacy_native),
    )
    with b1:
        b1.put("k1", memoryview(b"data"))
        assert b1.delete("k1", force=True) is True
        assert legacy_native.last_force_flags[-1] is True
        assert b1.exists("k1") is False

    # 2) 仅提供 batch_remove 的 store
    batch_only_native = FakeNativeStore(only_batch_remove=True)
    b2 = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        client_factory=lambda: FakeStoreClient(batch_only_native),
    )
    with b2:
        b2.put("k2", memoryview(b"data"))
        assert b2.delete("k2", force=False) is True
        assert b2.delete("k2", force=False) is False


# ---------------------------------------------------------------------------
# 4. 双池隔离与独立生命周期
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_dual_pool_isolation_concurrency_and_independent_close() -> None:
    block_native = FakeNativeStore()
    swa_native = FakeNativeStore()
    block_clients: list[FakeStoreClient] = []
    swa_clients: list[FakeStoreClient] = []

    def _mk_block() -> FakeStoreClient:
        c = FakeStoreClient(block_native)
        block_clients.append(c)
        return c

    def _mk_swa() -> FakeStoreClient:
        c = FakeStoreClient(swa_native)
        swa_clients.append(c)
        return c

    dual = DualMooncakeStorage.from_deepinfer_config(
        _make_dual_pools(),
        block_options=MooncakeClientOptions(pool_name="block", local_hostname="127.0.0.1:18111"),
        swa_options=MooncakeClientOptions(pool_name="swa", local_hostname="127.0.0.1:18211"),
        block_admin_url="http://127.0.0.1:9103",
        swa_admin_url="http://127.0.0.1:9203",
        block_client_factory=_mk_block,
        swa_client_factory=_mk_swa,
    )

    with dual:
        assert len(block_clients) == 1 and len(swa_clients) == 1
        assert block_clients[0] is not swa_clients[0]
        assert block_clients[0].connect_calls[0]["master_server_address"] == "127.0.0.1:50151"
        assert swa_clients[0].connect_calls[0]["master_server_address"] == "127.0.0.1:50251"
        assert block_clients[0].connect_calls[0]["global_segment_size"] == 0
        assert swa_clients[0].connect_calls[0]["global_segment_size"] == 0

        # 并发读写两池
        def _worker(backend: MooncakeStorageBackend, prefix: str) -> None:
            for i in range(12):
                k = f"{prefix}-{i}"
                v = f"val-{prefix}-{i}".encode() * 16
                backend.put(k, memoryview(v))
                out = bytearray(len(v))
                assert backend.get_into(k, memoryview(out)) is True
                assert bytes(out) == v

        with ThreadPoolExecutor(max_workers=4) as ex:
            f1 = ex.submit(_worker, dual.block, "blk")
            f2 = ex.submit(_worker, dual.swa, "swa")
            f1.result()
            f2.result()

        # 跨池严格隔离
        assert dual.block.exists("blk-0") is True
        assert dual.swa.exists("blk-0") is False
        assert dual.swa.exists("swa-0") is True
        assert dual.block.exists("swa-0") is False

        # 关闭 SWA 后，block 池完全不受影响
        assert dual.swa.close() is True
        assert dual.swa.is_connected is False
        assert dual.block.is_connected is True

        extra = b"after-swa-closed" * 4
        dual.block.put("blk-extra", memoryview(extra))
        buf = bytearray(len(extra))
        assert dual.block.get_into("blk-extra", memoryview(buf)) is True
        assert bytes(buf) == extra


@pytest.mark.smoke
def test_connect_all_strict_rollback_and_allow_partial() -> None:
    block_native = FakeNativeStore()
    swa_native = FakeNativeStore()
    swa_native.alive = False

    block_clients: list[FakeStoreClient] = []

    def _mk_block() -> FakeStoreClient:
        c = FakeStoreClient(block_native)
        block_clients.append(c)
        return c

    # allow_partial=False：swa 失败应回滚关闭已连接的 block
    dual_strict = DualMooncakeStorage.from_deepinfer_config(
        _make_dual_pools(),
        block_client_factory=_mk_block,
        swa_client_factory=lambda: FakeStoreClient(swa_native),
    )
    with pytest.raises(MooncakeConnectionError) as exc_info:
        dual_strict.connect_all(allow_partial=False)
    assert exc_info.value.pool == "swa"
    assert dual_strict.block.is_connected is False
    assert block_clients[-1].close_calls == 1

    # allow_partial=True：block 保持连接，swa 标记降级
    dual_partial = DualMooncakeStorage.from_deepinfer_config(
        _make_dual_pools(),
        block_options=MooncakeClientOptions(pool_name="block", degrade_on_error=True),
        swa_options=MooncakeClientOptions(pool_name="swa", degrade_on_error=True),
        block_client_factory=_mk_block,
        swa_client_factory=lambda: FakeStoreClient(swa_native),
    )
    errs = dual_partial.connect_all(allow_partial=True)
    try:
        assert errs["block"] is None
        assert isinstance(errs["swa"], MooncakeConnectionError)
        assert dual_partial.block.is_connected is True
        assert dual_partial.swa.is_connected is False
        assert dual_partial.swa.is_degraded is True

        # block 正常，swa 优雅降级
        dual_partial.block.put("k-ok", memoryview(b"1234"))
        out = bytearray(4)
        assert dual_partial.block.get_into("k-ok", memoryview(out)) is True
        assert bytes(out) == b"1234"
        assert dual_partial.swa.get_into("k-swa", memoryview(bytearray(4))) is False
    finally:
        dual_partial.close_all()


# ---------------------------------------------------------------------------
# 5. 错误分类、池满、超时与 Buffer 安全隔离
# ---------------------------------------------------------------------------


@pytest.mark.smoke
@pytest.mark.parametrize(
    "rc",
    [
        int(MooncakeErrorCode.NO_AVAILABLE_HANDLE),
        int(MooncakeErrorCode.BUFFER_OVERFLOW),
        int(MooncakeErrorCode.TENANT_QUOTA_EXCEEDED),
    ],
)
def test_pool_full_error_classification(rc: int) -> None:
    native = FakeNativeStore()
    native.put_rc_override = rc
    backend = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(pool_name="swa"),
        client_factory=lambda: FakeStoreClient(native),
    )
    with backend:
        with pytest.raises(MooncakePoolFullError) as exc_info:
            backend.put("k-full", memoryview(b"payload"))
        assert exc_info.value.error_code == rc
        assert backend.stats().pool_full_errors == 1
        # 单次池满不应将整个池短路为断连降级态
        assert backend.is_degraded is False


@pytest.mark.smoke
def test_get_into_never_masks_master_down_or_transfer_failure_as_miss() -> None:
    native = FakeNativeStore()
    backend = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(pool_name="block", degrade_on_error=False),
        client_factory=lambda: FakeStoreClient(native),
    )
    with backend:
        backend.put("k1", memoryview(b"abcd"))

        # 情形 A：对象在 Master 存在，但数据面传输返回空 -> MooncakeTransferError
        native.get_empty_override = True
        with pytest.raises(MooncakeTransferError):
            backend.get_into("k1", memoryview(bytearray(4)))
        native.get_empty_override = False

        # 情形 B：Master 宕机（get 返回空，探测返回 RPC_FAIL）-> MooncakeConnectionError
        native.alive = False
        with pytest.raises(MooncakeConnectionError) as exc_info:
            backend.get_into("k1", memoryview(bytearray(4)))
        assert exc_info.value.error_code == int(MooncakeErrorCode.RPC_FAIL)

        # 情形 C：RPC_TIMEOUT -> MooncakeTimeoutError
        native.alive = True
        native.get_empty_override = True
        native.get_size_rc_override = int(MooncakeErrorCode.RPC_TIMEOUT)
        with pytest.raises(MooncakeTimeoutError) as t_exc:
            backend.get_into("k1", memoryview(bytearray(4)))
        assert t_exc.value.error_code == int(MooncakeErrorCode.RPC_TIMEOUT)


@pytest.mark.smoke
def test_timeout_isolates_caller_buffers_and_close_skips_client_close_on_stuck_io() -> None:
    native = FakeNativeStore()
    client = FakeStoreClient(native)
    backend = MooncakeStorageBackend(
        MooncakePoolConfig(master_address="127.0.0.1:50151"),
        MooncakeClientOptions(
            pool_name="block",
            operation_timeout_s=0.05,
            close_drain_timeout_s=0.05,
            max_inflight=2,
        ),
        client_factory=lambda: client,
    )
    backend.connect()

    # 1) put 超时：调用方立刻覆写原 bytearray，后台 native 拿到的仍是独立副本
    native.put("existing", memoryview(b"1234"))
    gate = threading.Event()
    entered = threading.Event()
    native.gate_event = gate
    native.entered_event = entered

    src = bytearray(b"ORIGINAL")
    with pytest.raises(MooncakeTimeoutError):
        backend.put("slow-put", memoryview(src))
    assert entered.wait(timeout=1.0)
    src[:] = b"MUTATED!"  # 超时返回后调用方立即复用/修改 buffer
    gate.set()
    # 等待后台线程完成
    threading.Event().wait(0.05)
    assert native._data["slow-put"] == b"ORIGINAL"

    # 2) get_into 超时：后台晚到的返回绝不写入调用方 target
    gate2 = threading.Event()
    entered2 = threading.Event()
    native.gate_event = gate2
    native.entered_event = entered2

    dst = bytearray(b"ZZZZ")
    with pytest.raises(MooncakeTimeoutError):
        backend.get_into("existing", memoryview(dst))
    assert entered2.wait(timeout=1.0)

    # 3) 在途 native 调用卡死期间调用 close()：排空超时应返回 False 且跳过 client.close()
    drained = backend.close()
    assert drained is False
    assert client.close_calls == 0

    # 放行后台线程后，验证调用方 dst 仍未被触碰
    gate2.set()
    threading.Event().wait(0.05)
    assert dst == bytearray(b"ZZZZ")


# ---------------------------------------------------------------------------
# 6. 独立 Master 故障降级、退避短路、重连恢复与健康检查
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_independent_master_failure_degrades_swa_only_and_recovers_on_reconnect() -> None:
    now = [100.0]

    def _clock() -> float:
        return now[0]

    block_native = FakeNativeStore()
    swa_native = FakeNativeStore()

    dual = DualMooncakeStorage.from_deepinfer_config(
        _make_dual_pools(),
        block_options=MooncakeClientOptions(
            pool_name="block",
            local_hostname="127.0.0.1:18111",
            degrade_on_error=True,
            reconnect_backoff_s=10.0,
        ),
        swa_options=MooncakeClientOptions(
            pool_name="swa",
            local_hostname="127.0.0.1:18211",
            degrade_on_error=True,
            reconnect_backoff_s=10.0,
        ),
        block_client_factory=lambda: FakeStoreClient(block_native),
        swa_client_factory=lambda: FakeStoreClient(swa_native),
        clock=_clock,
    )

    dual.connect_all()
    try:
        dual.block.put("b1", memoryview(b"BLOCKDATA"))
        dual.swa.put("s1", memoryview(b"SWADATA!"))
        assert dual.block.health_check() is True
        assert dual.swa.health_check() is True

        # 仅让 SWA Master 宕机
        swa_native.alive = False
        calls_before = swa_native.call_count

        # 第一次 SWA 调用探测失败并进入降级态
        assert dual.swa.get_into("s1", memoryview(bytearray(8))) is False
        assert dual.swa.is_degraded is True
        assert dual.swa.stats().degraded_ops == 1
        calls_after_first = swa_native.call_count
        assert calls_after_first > calls_before

        # 退避窗口（10s）内后续 SWA 调用直接短路，不再打死掉的 Master
        now[0] += 3.0
        assert dual.swa.exists("s1") is False
        dual.swa.put("s2", memoryview(b"IGNORED!"))
        assert dual.swa.delete("s1") is False
        assert swa_native.call_count == calls_after_first
        assert dual.swa.stats().degraded_ops == 4

        # 同期 block 池完全不受影响，持续正常读写
        blk_out = bytearray(9)
        assert dual.block.get_into("b1", memoryview(blk_out)) is True
        assert bytes(blk_out) == b"BLOCKDATA"
        dual.block.put("b2", memoryview(b"STILL_UP!"))
        assert dual.block.exists("b2") is True
        assert dual.block.is_degraded is False

        # 即使 degrade_on_error=True，数据长度不符错误也绝不能被吞掉
        with pytest.raises(MooncakeSizeMismatchError):
            dual.block.get_into("b1", memoryview(bytearray(4)))

        # 退避窗口过期后再次探测仍失败会刷新退避；健康检查返回 False
        now[0] += 15.0
        assert dual.swa.health_check() is False

        # 恢复 SWA Master 并安全重连
        swa_native.alive = True
        dual.swa.reconnect()
        assert dual.swa.is_connected is True
        assert dual.swa.is_degraded is False
        assert dual.swa.stats().reconnects == 1
        assert dual.swa.health_check() is True

        dual.swa.put("s-recovered", memoryview(b"RECOVERED"))
        rec_buf = bytearray(9)
        assert dual.swa.get_into("s-recovered", memoryview(rec_buf)) is True
        assert bytes(rec_buf) == b"RECOVERED"
    finally:
        res = dual.close_all()
        assert res == {"block": True, "swa": True}


# ---------------------------------------------------------------------------
# 7. 部署脚本语法、干跑校验与冒烟自检
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_shell_scripts_syntax_and_dry_run() -> None:
    shell_files = [
        _SCRIPTS_DIR / "common.sh",
        _SCRIPTS_DIR / "start_dual_pool.sh",
        _SCRIPTS_DIR / "stop_dual_pool.sh",
        _SCRIPTS_DIR / "add_segment_node.sh",
        _SCRIPTS_DIR / "eval_a5_phase3.sh",
        _SCRIPTS_DIR / "presets" / "smoke.env",
        _SCRIPTS_DIR / "presets" / "small_16g.env",
        _SCRIPTS_DIR / "presets" / "small_64g.env",
        _SCRIPTS_DIR / "presets" / "block_nof_ssd.env",
    ]
    for path in shell_files:
        assert path.is_file(), f"missing script file: {path}"
        assert b"\r\n" not in path.read_bytes(), f"CRLF detected in {path}"
        proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed for {path}: {proc.stderr}"

    eval_script = _SCRIPTS_DIR / "eval_a5_phase3.sh"
    assert os.access(eval_script, os.X_OK), f"eval_a5_phase3.sh is not executable: {eval_script}"
    eval_help = subprocess.run(
        ["bash", str(eval_script), "--help"],
        capture_output=True,
        text=True,
    )
    assert eval_help.returncode == 0, f"eval_a5_phase3.sh --help failed: {eval_help.stderr}"
    assert "--eviction-gib" in eval_help.stdout

    eval_dry = subprocess.run(
        [
            "bash",
            str(eval_script),
            "--host-ip",
            "127.0.0.1",
            "--preset",
            "small-16g",
            "--protocol",
            "tcp",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert eval_dry.returncode == 0, f"eval_a5_phase3.sh --dry-run failed: {eval_dry.stderr}\n{eval_dry.stdout}"
    assert "eval_a5_phase3 configuration validated cleanly" in eval_dry.stdout
    assert "put_batch unavailable count == 0" in eval_dry.stdout

    # 三套 DRAM 预设干跑通过（完全向后兼容）
    for preset in ("smoke", "small-16g", "small-64g"):
        proc = subprocess.run(
            ["bash", str(_SCRIPTS_DIR / "start_dual_pool.sh"), "--preset", preset, "--dry-run"],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"dry-run failed for {preset}: {proc.stderr}\n{proc.stdout}"
        assert "dual-pool configuration validated cleanly" in proc.stdout
        assert "[dry-run] block_store:" in proc.stdout
        assert "[dry-run] swa_store:" in proc.stdout

    # 新增 block-nof-ssd 预设干跑通过：block 走 NoF SSD（不挂 DRAM store），SWA 保持 DRAM
    proc_nof = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "block-nof-ssd",
            "--host-ip",
            "10.0.0.10",
            "--block-nof-targets",
            "ip:10.0.0.21 path:/home/spdk;ip:10.0.0.22 path:/home/spdk",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_nof.returncode == 0, f"dry-run failed for block-nof-ssd: {proc_nof.stderr}\n{proc_nof.stdout}"
    assert "media=nof_ssd replica=(mem=0,nof=1)" in proc_nof.stdout
    assert "media=dram replica=(mem=1,nof=0)" in proc_nof.stdout
    assert "--nof_eviction_high_watermark_ratio=0.90" in proc_nof.stdout
    assert "mooncake.mooncake_ssd_register" in proc_nof.stdout
    assert "[dry-run] block_store:" not in proc_nof.stdout
    assert "[dry-run] swa_store:" in proc_nof.stdout
    assert "dual-pool configuration validated cleanly" in proc_nof.stdout

    # block-nof-ssd 未指定 --block-nof-targets 时，打印 MountNoFSegment / mooncake_ssd_register 指引
    proc_nof_hint = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "block-nof-ssd",
            "--host-ip",
            "10.0.0.10",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_nof_hint.returncode == 0, proc_nof_hint.stderr
    assert "MountNoFSegment" in proc_nof_hint.stdout

    # Worker global_segment_size 放开 >= 0：0 与正数允许，负数拒绝
    proc_worker_pos = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "smoke",
            "--block-worker-segment-bytes",
            str(64 * 1024 * 1024),
            "--swa-worker-segment-bytes",
            "0",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_worker_pos.returncode == 0, proc_worker_pos.stderr
    assert "worker_seg=67108864B" in proc_worker_pos.stdout

    proc_worker_neg = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "smoke",
            "--block-worker-segment-bytes",
            "-1",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_worker_neg.returncode != 0
    assert "BLOCK_WORKER_GLOBAL_SEGMENT_SIZE must be >= 0" in proc_worker_neg.stderr

    # 集中式 metadata server（etcd / redis）：独立端点通过，共享端点必须拦截
    proc_etcd_ok = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "block-nof-ssd",
            "--host-ip",
            "10.0.0.10",
            "--metadata-mode",
            "etcd",
            "--block-metadata-server",
            "etcd://10.0.0.5:2379",
            "--swa-metadata-server",
            "etcd://10.0.0.5:2389",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_etcd_ok.returncode == 0, proc_etcd_ok.stderr
    assert "meta=etcd://10.0.0.5:2379" in proc_etcd_ok.stdout
    assert "meta=etcd://10.0.0.5:2389" in proc_etcd_ok.stdout

    proc_etcd_dup = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "block-nof-ssd",
            "--host-ip",
            "10.0.0.10",
            "--metadata-mode",
            "etcd",
            "--block-metadata-server",
            "etcd://10.0.0.5:2379",
            "--swa-metadata-server",
            "etcd://10.0.0.5:2379",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_etcd_dup.returncode != 0
    assert "metadata server collision" in proc_etcd_dup.stderr

    # 端口冲突必须被拦截
    env_conflict = dict(os.environ)
    env_conflict["BLOCK_MASTER_RPC_PORT"] = "50151"
    env_conflict["SWA_MASTER_RPC_PORT"] = "50151"
    proc_bad = subprocess.run(
        ["bash", str(_SCRIPTS_DIR / "start_dual_pool.sh"), "--preset", "smoke", "--dry-run"],
        env=env_conflict,
        capture_output=True,
        text=True,
    )
    assert proc_bad.returncode != 0
    assert "port collision" in proc_bad.stderr

    # Ascend 协议使用环回地址必须被拦截
    proc_loopback = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "start_dual_pool.sh"),
            "--preset",
            "smoke",
            "--protocol",
            "ascend",
            "--host-ip",
            "127.0.0.1",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_loopback.returncode != 0
    assert "non-loopback" in proc_loopback.stderr

    # 多节点追加 DRAM segment 干跑通过（默认 RDMA）
    proc_add = subprocess.run(
        [
            "bash",
            str(_SCRIPTS_DIR / "add_segment_node.sh"),
            "--pool",
            "block",
            "--master",
            "10.0.0.1:50151",
            "--segment-bytes",
            str(32 * 1024**3),
            "--host-ip",
            "10.0.0.2",
            "--te-port",
            "18102",
            "--protocol",
            "rdma",
            "--device-name",
            "mlx5_0",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_add.returncode == 0, proc_add.stderr


@pytest.mark.smoke
def test_real_store_client_connect_crud_error_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证默认路径直接复用 kvcm.backends.mooncake.client.StoreClient.connect/close。"""
    setup_records: list[tuple[Any, ...]] = []
    close_count = [0]
    backing = FakeNativeStore()

    class _FakeMooncakeDistributedStore:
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
            setup_records.append(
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
            return 0 if backing.alive else int(MooncakeErrorCode.RPC_FAIL)

        def close(self) -> None:
            close_count[0] += 1

        def put(self, key: str, value: bytes, config: Any = None) -> int:
            return backing.put(key, value, config)

        def get_buffer(self, key: str) -> Any:
            return backing.get_buffer(key)

        def get_size(self, key: str) -> int:
            return backing.get_size(key)

        def is_exist(self, key: str) -> int:
            return backing.is_exist(key)

        def remove(self, key: str, force: bool = False) -> int:
            return backing.remove(key, force=force)

    class _FakeReplicateConfig:
        def __init__(self) -> None:
            self.replica_num = 0

    mod = types.ModuleType("mooncake.store")
    mod.MooncakeDistributedStore = _FakeMooncakeDistributedStore  # type: ignore[attr-defined]
    mod.ReplicateConfig = _FakeReplicateConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", types.ModuleType("mooncake"))
    monkeypatch.setitem(sys.modules, "mooncake.store", mod)

    # 不注入 client_factory：走真实 _default_client_factory -> StoreClient
    pool_cfg = MooncakePoolConfig(
        master_address="127.0.0.1:50151",
        segment_bytes=16 * 1024**3,
        metadata_server="P2PHANDSHAKE",
    )
    opts = MooncakeClientOptions(
        pool_name="block",
        local_hostname="127.0.0.1:18111",
        local_buffer_size=32 * 1024 * 1024,
        protocol="tcp",
    )
    backend = MooncakeStorageBackend(pool_cfg, opts)
    with backend:
        assert len(setup_records) == 1
        host, meta, seg_size, buf_size, proto, dev, master = setup_records[0]
        assert host == "127.0.0.1:18111"
        assert meta == "P2PHANDSHAKE"
        assert seg_size == 0  # 默认 0（纯客户端），绝不自动套用 pool_cfg.segment_bytes
        assert buf_size == 32 * 1024 * 1024
        assert proto == "tcp"
        assert dev == ""
        assert master == "127.0.0.1:50151"

        backend.put("real-client-k", memoryview(b"hello-world"))
        assert backend.exists("real-client-k") is True
        dst = bytearray(11)
        assert backend.get_into("real-client-k", memoryview(dst)) is True
        assert bytes(dst) == b"hello-world"
        assert backend.delete("real-client-k", force=True) is True
        assert backend.exists("real-client-k") is False

    assert close_count[0] == 1

    # 显式配置正数 global_segment_size 时原样透传给 StoreClient.connect -> setup()
    opts_pos = MooncakeClientOptions(
        pool_name="block",
        local_hostname="127.0.0.1:18112",
        global_segment_size=64 * 1024 * 1024,
        local_buffer_size=32 * 1024 * 1024,
        protocol="tcp",
    )
    with MooncakeStorageBackend(pool_cfg, opts_pos):
        assert setup_records[-1][2] == 64 * 1024 * 1024

    # Master 不可用时，StoreClient.connect 的 rc=-900 被包装为 MooncakeConnectionError
    backing.alive = False
    failing = MooncakeStorageBackend(pool_cfg, opts)
    with pytest.raises(MooncakeConnectionError) as exc_info:
        failing.connect()
    assert exc_info.value.error_code == int(MooncakeErrorCode.RPC_FAIL)
    failing.close()


@pytest.mark.smoke
def test_smoke_dual_pool_script_self_test() -> None:
    proc = subprocess.run(
        [sys.executable, str(_SCRIPTS_DIR / "smoke_dual_pool.py"), "--self-test"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "ALL SELF-TEST STAGES PASSED" in proc.stdout
