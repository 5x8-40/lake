# SPDX-License-Identifier: Apache-2.0
"""Dual-pool Mooncake Store backend (block + swa tenants) for DeepInfer-turbo.

Design invariants:
- Pure lazy imports: no top-level imports of ``mooncake``, ``torch``, or
  ``torch_npu``, so CPU-only test environments can import and test safely.
- Strict physical tenant isolation: ``block`` and ``swa`` pools use independent
  ``MooncakePoolClient`` instances, executors, in-flight semaphores, health
  states, and by default distinct ``mooncake_master`` endpoints so block-pool
  eviction pressure never evicts SWA boundary states.
- Pure-client worker default: ``global_segment_size=0`` keeps inference workers
  from contributing local DRAM segments that would vanish on worker exit.
- Ascend runtime guards: defers ``RTLD_GLOBAL`` OpenSSL 3 preload until right
  before importing ``mooncake.store`` (avoiding Python ``_ssl`` conflicts) and
  initializes the NPU ACL device context before ``store.setup()`` to avoid
  ``EE1001 / rc=-600`` failures on Ascend NPU builds of Mooncake.
"""

from __future__ import annotations

import ctypes
import enum
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KV_POOL_TENANTS: tuple[str, str] = ("block", "swa")
KV_CONNECTOR_MOONCAKE_STORE: str = "MooncakeStoreConnector"
DEFAULT_KV_POOL_TTL_S: int = 3600
WORKER_GLOBAL_SEGMENT_SIZE: int = 0

DEFAULT_BLOCK_MASTER: str = "127.0.0.1:50151"
DEFAULT_SWA_MASTER: str = "127.0.0.1:50251"
DEFAULT_METADATA_SERVER: str = "P2PHANDSHAKE"
DEFAULT_LOCAL_HOSTNAME: str = "127.0.0.1"
DEFAULT_PROTOCOL: str = "tcp"
DEFAULT_LOCAL_BUFFER_SIZE: int = 128 << 20  # 128 MiB

ALLOWED_PROTOCOLS: frozenset[str] = frozenset(
    {"tcp", "rdma", "ascend", "efa", "cxi", "cxl", "nvlink"}
)

DEFAULT_ASCEND_LOCAL_COMM_RES_DIR: str = "/etc/hixlep"
_OPENSSL_PRELOAD_PATHS: tuple[str, ...] = (
    "/usr/lib64/libcrypto.so.3",
    "/usr/lib64/libssl.so.3",
)

SMALL_16G_PRESET: dict[str, dict[str, Any]] = {
    "block": {
        "master_rpc_port": 50151,
        "master_metrics_port": 9103,
        "segment_bytes": 16 << 30,  # 16 GiB DRAM
        "replica_num": 1,
        "global_segment_size": WORKER_GLOBAL_SEGMENT_SIZE,
    },
    "swa": {
        "master_rpc_port": 50251,
        "master_metrics_port": 9203,
        "segment_bytes": 2 << 30,  # 2 GiB DRAM
        "replica_num": 1,
        "global_segment_size": WORKER_GLOBAL_SEGMENT_SIZE,
    },
}


class MooncakeErrorCode(enum.IntEnum):
    """Subset of Mooncake Store error codes aligned with types.h."""

    OK = 0
    INTERNAL_ERROR = -1
    BUFFER_OVERFLOW = -10
    NOT_REGISTERED = -12
    SEGMENT_NOT_FOUND = -101
    CLIENT_NOT_FOUND = -103
    NO_AVAILABLE_HANDLE = -200
    INVALID_KEY = -400
    WRITE_FAIL = -500
    INVALID_PARAMS = -600
    ILLEGAL_CLIENT = -601
    INVALID_WRITE = -700
    INVALID_READ = -701
    REPLICA_IS_NOT_READY = -703
    OBJECT_NOT_FOUND = -704
    OBJECT_ALREADY_EXISTS = -705
    OBJECT_HAS_LEASE = -706
    LEASE_EXPIRED = -707
    REPLICA_NOT_FOUND = -710
    REPLICA_IS_GONE = -712
    TRANSFER_FAIL = -800
    CHECKSUM_MISMATCH = -801
    RPC_FAIL = -900
    RPC_TIMEOUT = -901
    TENANT_QUOTA_EXCEEDED = -1700


_MISS_ERROR_CODES: frozenset[int] = frozenset(
    {
        MooncakeErrorCode.OBJECT_NOT_FOUND,
        MooncakeErrorCode.REPLICA_NOT_FOUND,
        MooncakeErrorCode.REPLICA_IS_GONE,
    }
)


def is_swa_key(key: str) -> bool:
    """Return True if *key* belongs to the SWA tenant pool.

    Recognizes both canonical PrefixHasher keys (``{ns}:st:{fp}:{idx}:{hex}``)
    and legacy suffix keys (``*.st``).
    """
    if not isinstance(key, str):
        return False
    return ":st:" in key or key.endswith(".st")


def preload_openssl_globally(
    paths: Sequence[str] = _OPENSSL_PRELOAD_PATHS,
) -> list[str]:
    """Best-effort RTLD_GLOBAL preload of system OpenSSL 3 libraries.

    On HCE 3.0 / Ascend environments, importing ``mooncake.store`` after
    ``torch`` / ``torch_npu`` can fail with unresolved ``OPENSSL_3.0.0``
    symbols in transitive libraries if OpenSSL 3 is not promoted globally,
    while process-wide ``LD_PRELOAD`` can interfere with venv Python ``_ssl``.
    Calling this right before importing ``mooncake.store`` resolves both.
    """
    loaded: list[str] = []
    for lib_path in paths:
        try:
            ctypes.CDLL(lib_path, mode=ctypes.RTLD_GLOBAL)
            loaded.append(lib_path)
        except OSError:
            continue
    return loaded


def ensure_npu_acl_context(protocol: str, ascend_device: int = 0) -> bool:
    """Ensure the Ascend ACL device context is initialized before store.setup().

    Ascend NPU builds of Mooncake initialize AscendDirect hooks even when
    ``protocol="tcp"``; calling ``store.setup()`` without an active ACL context
    produces ``EE1001: ctx is NULL / rc=-600``.
    """
    if protocol == "ascend":
        import torch
        import torch_npu  # noqa: F401

        torch.npu.set_device(ascend_device)
        return True

    try:
        import torch
        import torch_npu  # noqa: F401
    except ImportError:
        return False

    npu = getattr(torch, "npu", None)
    if npu is None:
        return False
    is_available = getattr(npu, "is_available", None)
    if not callable(is_available) or not is_available():
        return False
    npu.set_device(ascend_device)
    return True


def load_ascend_local_comm_res(
    ascend_device: int | str,
    *,
    comm_res_dir: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
) -> str | None:
    """Load per-NPU UB endpoint JSON into ``ASCEND_LOCAL_COMM_RES`` if present."""
    if not overwrite and os.environ.get("ASCEND_LOCAL_COMM_RES"):
        return os.environ["ASCEND_LOCAL_COMM_RES"]

    dev_str = str(ascend_device).strip()
    if not dev_str:
        return None
    base_dir = (
        os.fspath(comm_res_dir)
        if comm_res_dir is not None
        else (
            os.environ.get("ASCEND_LOCAL_COMM_RES_PATH", "").strip()
            or DEFAULT_ASCEND_LOCAL_COMM_RES_DIR
        )
    )
    path = Path(base_dir) / f"ub_endpoint_npu_{dev_str}.json"
    try:
        if not path.is_file():
            return None
        content = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content:
        return None
    os.environ["ASCEND_LOCAL_COMM_RES"] = content
    return content


def _normalize_master_addr(addr: str) -> str:
    return addr.strip().rstrip("/").lower()


def _normalize_batch_rc(result: Any) -> int:
    """Normalize Mooncake put_batch / batch_put_from return value to a single int.

    Some Mooncake wheel versions return a single ``int`` while others return
    ``list[int]`` (per-key return codes). Returning ``0`` means every item
    succeeded; otherwise returns the first non-zero error code.
    """
    if isinstance(result, bool):
        return 0 if result else int(MooncakeErrorCode.INTERNAL_ERROR)
    if isinstance(result, int):
        return result
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes, bytearray)):
        for item in result:
            if isinstance(item, bool):
                if not item:
                    return int(MooncakeErrorCode.INTERNAL_ERROR)
            elif isinstance(item, int):
                if item != 0:
                    return item
            else:
                return int(MooncakeErrorCode.INTERNAL_ERROR)
        return 0
    return int(MooncakeErrorCode.INTERNAL_ERROR)


def _normalize_exists_list(result: Any, expected_len: int) -> list[int]:
    """Normalize Mooncake batch_is_exist results to ``0`` / ``1`` flags.

    Negative error codes (e.g. ``-900`` RPC_FAIL or ``-704`` NOT_FOUND) are
    normalized to ``0`` (miss) so callers never treat non-zero errors as truthy.
    """
    if not isinstance(result, Sequence) or isinstance(result, (str, bytes, bytearray)):
        return [0] * expected_len
    out: list[int] = []
    for idx in range(expected_len):
        if idx >= len(result):
            out.append(0)
            continue
        val = result[idx]
        if val is True or (isinstance(val, int) and not isinstance(val, bool) and val == 1):
            out.append(1)
        else:
            out.append(0)
    return out


def _new_pool_stats() -> dict[str, int]:
    return {
        "exists_calls": 0,
        "exists_keys": 0,
        "exists_hits": 0,
        "exists_errors": 0,
        "put_calls": 0,
        "put_keys": 0,
        "put_bytes": 0,
        "put_errors": 0,
        "get_calls": 0,
        "get_keys": 0,
        "get_hits": 0,
        "get_misses": 0,
        "get_bytes": 0,
        "get_errors": 0,
        "registered_buffers": 0,
    }


@dataclass(frozen=True)
class MooncakeTenantConfig:
    """Configuration for one isolated Mooncake tenant pool."""

    tenant: str
    master_server_address: str
    metadata_server: str = DEFAULT_METADATA_SERVER
    protocol: str = DEFAULT_PROTOCOL
    local_hostname: str = DEFAULT_LOCAL_HOSTNAME
    device_name: str = ""
    global_segment_size: int = WORKER_GLOBAL_SEGMENT_SIZE
    local_buffer_size: int = DEFAULT_LOCAL_BUFFER_SIZE
    ascend_device: int = 0
    ttl_s: int = DEFAULT_KV_POOL_TTL_S
    max_inflight: int = 16
    timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if self.tenant not in KV_POOL_TENANTS:
            raise ValueError(
                f"tenant must be one of {KV_POOL_TENANTS}, got {self.tenant!r}"
            )
        if not self.master_server_address or not self.master_server_address.strip():
            raise ValueError(f"{self.tenant}: master_server_address must be non-empty")
        if self.protocol not in ALLOWED_PROTOCOLS:
            raise ValueError(
                f"{self.tenant}: unsupported protocol {self.protocol!r}, "
                f"allowed={sorted(ALLOWED_PROTOCOLS)}"
            )
        if self.global_segment_size < 0:
            raise ValueError(
                f"{self.tenant}: global_segment_size must be >= 0, "
                f"got {self.global_segment_size}"
            )
        if self.local_buffer_size <= 0:
            raise ValueError(
                f"{self.tenant}: local_buffer_size must be > 0, "
                f"got {self.local_buffer_size}"
            )
        if self.max_inflight < 1:
            raise ValueError(
                f"{self.tenant}: max_inflight must be >= 1, got {self.max_inflight}"
            )
        if self.timeout_s <= 0:
            raise ValueError(
                f"{self.tenant}: timeout_s must be > 0, got {self.timeout_s}"
            )


@dataclass(frozen=True)
class DualPoolConfig:
    """Top-level configuration for dual-pool (block + swa) Mooncake L2 storage."""

    block: MooncakeTenantConfig
    swa: MooncakeTenantConfig
    enabled: bool = True
    connector: str = KV_CONNECTOR_MOONCAKE_STORE
    staging_mb: int = 256
    sync_write: bool = False
    direct_hbm: bool = False
    allow_shared_master: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.block.tenant != "block":
            raise ValueError(f"block config must have tenant='block', got {self.block.tenant!r}")
        if self.swa.tenant != "swa":
            raise ValueError(f"swa config must have tenant='swa', got {self.swa.tenant!r}")
        if not self.allow_shared_master and (
            _normalize_master_addr(self.block.master_server_address)
            == _normalize_master_addr(self.swa.master_server_address)
        ):
            raise ValueError(
                "block and swa pools must target distinct mooncake_master endpoints "
                "for eviction isolation (set allow_shared_master=True to override)"
            )
        if self.staging_mb <= 0:
            raise ValueError(f"staging_mb must be > 0, got {self.staging_mb}")

    @classmethod
    def small_16g(
        cls,
        *,
        host: str = "127.0.0.1",
        protocol: str = DEFAULT_PROTOCOL,
        local_hostname: str | None = None,
        metadata_server: str = DEFAULT_METADATA_SERVER,
        device_name: str = "",
        ascend_device: int = 0,
        staging_mb: int = 256,
        sync_write: bool = False,
    ) -> DualPoolConfig:
        """Build a DualPoolConfig matching the validated small_16g preset."""
        local_host = local_hostname or host
        return cls(
            block=MooncakeTenantConfig(
                tenant="block",
                master_server_address=f"{host}:{SMALL_16G_PRESET['block']['master_rpc_port']}",
                metadata_server=metadata_server,
                protocol=protocol,
                local_hostname=local_host,
                device_name=device_name,
                global_segment_size=WORKER_GLOBAL_SEGMENT_SIZE,
                ascend_device=ascend_device,
            ),
            swa=MooncakeTenantConfig(
                tenant="swa",
                master_server_address=f"{host}:{SMALL_16G_PRESET['swa']['master_rpc_port']}",
                metadata_server=metadata_server,
                protocol=protocol,
                local_hostname=local_host,
                device_name=device_name,
                global_segment_size=WORKER_GLOBAL_SEGMENT_SIZE,
                ascend_device=ascend_device,
            ),
            staging_mb=staging_mb,
            sync_write=sync_write,
        )

    @classmethod
    def from_moriio_config(cls, cfg: Any) -> DualPoolConfig:
        """Parse a ``MoRIIOConfig`` instance or raw ``kv_transfer_config`` dict."""
        if isinstance(cfg, DualPoolConfig):
            return cfg

        if isinstance(cfg, Mapping):
            raw = dict(cfg)
            connector = str(raw.get("kv_connector", KV_CONNECTOR_MOONCAKE_STORE))
            kv_pool = raw.get("kv_pool") if isinstance(raw.get("kv_pool"), Mapping) else raw
            enabled = bool(kv_pool.get("enabled", raw.get("kv_pool_enabled", True)))
            store_section = kv_pool.get("store") if isinstance(kv_pool.get("store"), Mapping) else {}
        else:
            connector = str(getattr(cfg, "kv_connector", KV_CONNECTOR_MOONCAKE_STORE))
            enabled = bool(getattr(cfg, "kv_pool_enabled", True))
            store_attr = getattr(cfg, "store", None)
            if isinstance(store_attr, Mapping):
                store_section = dict(store_attr)
            else:
                store_section = {}
            kv_pool = getattr(cfg, "kv_pool", None)
            if not isinstance(kv_pool, Mapping):
                kv_pool = {}

        default_proto = str(kv_pool.get("protocol", DEFAULT_PROTOCOL))
        default_meta = str(kv_pool.get("metadata_server", DEFAULT_METADATA_SERVER))
        default_host = str(kv_pool.get("local_hostname", DEFAULT_LOCAL_HOSTNAME))
        default_dev = str(kv_pool.get("device_name", ""))
        default_ttl = int(kv_pool.get("ttl_s", DEFAULT_KV_POOL_TTL_S))
        default_ascend_dev = int(kv_pool.get("ascend_device", 0))

        def _build_tenant(name: str, default_master: str) -> MooncakeTenantConfig:
            t_raw = store_section.get(name, {})
            if not isinstance(t_raw, Mapping):
                t_raw = {}
            return MooncakeTenantConfig(
                tenant=name,
                master_server_address=str(t_raw.get("master_server_address", default_master)),
                metadata_server=str(t_raw.get("metadata_server", default_meta)),
                protocol=str(t_raw.get("protocol", default_proto)),
                local_hostname=str(t_raw.get("local_hostname", default_host)),
                device_name=str(t_raw.get("device_name", default_dev)),
                global_segment_size=int(
                    t_raw.get("global_segment_size", WORKER_GLOBAL_SEGMENT_SIZE)
                ),
                local_buffer_size=int(
                    t_raw.get("local_buffer_size", DEFAULT_LOCAL_BUFFER_SIZE)
                ),
                ascend_device=int(t_raw.get("ascend_device", default_ascend_dev)),
                ttl_s=int(t_raw.get("ttl_s", default_ttl)),
                max_inflight=int(t_raw.get("max_inflight", 16)),
                timeout_s=float(t_raw.get("timeout_s", 10.0)),
            )

        return cls(
            block=_build_tenant("block", DEFAULT_BLOCK_MASTER),
            swa=_build_tenant("swa", DEFAULT_SWA_MASTER),
            enabled=enabled,
            connector=connector,
            staging_mb=int(kv_pool.get("staging_mb", 256)),
            sync_write=bool(kv_pool.get("sync_write", False)),
            direct_hbm=bool(kv_pool.get("direct_hbm", False)),
            allow_shared_master=bool(kv_pool.get("allow_shared_master", False)),
        )


def _default_store_factory() -> Any:
    preload_openssl_globally()
    from mooncake.store import MooncakeDistributedStore

    return MooncakeDistributedStore()


class MooncakePoolClient:
    """Isolated client wrapper for a single Mooncake tenant pool."""

    def __init__(
        self,
        config: MooncakeTenantConfig,
        *,
        store_factory: Callable[[], Any] | None = None,
        acl_init_fn: Callable[[str, int], bool] | None = None,
        openssl_preload_fn: Callable[[], list[str]] | None = None,
        comm_res_loader: Callable[[int | str], str | None] | None = None,
    ) -> None:
        self.config = config
        self._store_factory = store_factory or _default_store_factory
        self._acl_init_fn = acl_init_fn or ensure_npu_acl_context
        self._openssl_preload_fn = openssl_preload_fn or preload_openssl_globally
        self._comm_res_loader = comm_res_loader or load_ascend_local_comm_res

        self._store: Any | None = None
        self._lock = threading.RLock()
        self._inflight = threading.Semaphore(config.max_inflight)
        self._executor = ThreadPoolExecutor(
            max_workers=min(4, max(1, config.max_inflight)),
            thread_name_prefix=f"mc-{config.tenant}",
        )
        self._registered_ptrs: set[int] = set()
        self._connected = False
        self._closed = False
        self._healthy = False
        self._last_error: str = ""
        self._stats = _new_pool_stats()

    @property
    def tenant(self) -> str:
        return self.config.tenant

    @property
    def connected(self) -> bool:
        return self._connected and not self._closed

    @property
    def healthy(self) -> bool:
        return self._healthy and not self._closed

    @property
    def last_error(self) -> str:
        return self._last_error

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def _inc(self, **deltas: int) -> None:
        with self._lock:
            for k, v in deltas.items():
                self._stats[k] = self._stats.get(k, 0) + v

    def connect(self) -> None:
        """Initialize runtime guards and call ``MooncakeDistributedStore.setup``."""
        with self._lock:
            if self._closed:
                raise RuntimeError(f"MooncakePoolClient({self.tenant}) is already closed")
            if self._connected:
                return

            if self.config.protocol == "ascend":
                self._comm_res_loader(self.config.ascend_device)
                self._acl_init_fn(self.config.protocol, self.config.ascend_device)
            self._openssl_preload_fn()

            def _do_setup() -> tuple[Any, Any]:
                st = self._store_factory()
                code = st.setup(
                    self.config.local_hostname,
                    self.config.metadata_server,
                    self.config.global_segment_size,
                    self.config.local_buffer_size,
                    self.config.protocol,
                    self.config.device_name,
                    self.config.master_server_address,
                )
                return st, code

            store, rc = _do_setup()
            if (
                self.config.protocol != "ascend"
                and isinstance(rc, int)
                and rc == int(MooncakeErrorCode.INVALID_PARAMS)
            ):
                # Legacy NPU Mooncake wheels require an active ACL context even on TCP
                # (returning -600 / EE1001). Lazily initialize ACL and retry setup once.
                if self._acl_init_fn(self.config.protocol, self.config.ascend_device):
                    if hasattr(store, "close"):
                        try:
                            store.close()
                        except Exception:
                            pass
                    store, rc = _do_setup()

            if isinstance(rc, int) and rc != 0:
                self._healthy = False
                self._last_error = f"setup failed with rc={rc}"
                raise RuntimeError(
                    f"MooncakePoolClient({self.tenant}) setup failed: rc={rc} "
                    f"(master={self.config.master_server_address}, protocol={self.config.protocol})"
                )

            self._store = store
            self._connected = True
            self._healthy = True
            self._last_error = ""

    def _require_store(self) -> Any:
        if self._closed:
            raise RuntimeError(f"MooncakePoolClient({self.tenant}) is closed")
        if not self._connected or self._store is None:
            self.connect()
        return self._store

    def register_buffer(self, ptr: int, size: int) -> bool:
        """Register a host or device memory range with this pool's Transfer Engine."""
        if ptr <= 0 or size <= 0:
            raise ValueError(f"invalid buffer registration: ptr={ptr}, size={size}")
        with self._lock:
            store = self._require_store()
            if ptr in self._registered_ptrs:
                return True
            rc = store.register_buffer(ptr, size)
            if isinstance(rc, int) and rc != 0:
                self._last_error = f"register_buffer failed with rc={rc}"
                logger.warning(
                    "[MooncakePool:%s] register_buffer(ptr=%#x, size=%d) failed rc=%d",
                    self.tenant,
                    ptr,
                    size,
                    rc,
                )
                return False
            self._registered_ptrs.add(ptr)
            self._stats["registered_buffers"] = len(self._registered_ptrs)
            return True

    def unregister_buffer(self, ptr: int) -> None:
        """Best-effort unregister a previously registered buffer."""
        with self._lock:
            if ptr not in self._registered_ptrs:
                return
            store = self._store
            self._registered_ptrs.discard(ptr)
            self._stats["registered_buffers"] = len(self._registered_ptrs)
            if store is not None and hasattr(store, "unregister_buffer"):
                try:
                    store.unregister_buffer(ptr)
                except Exception as exc:  # pragma: no cover - defensive cleanup
                    logger.debug(
                        "[MooncakePool:%s] unregister_buffer(%#x) ignored: %s",
                        self.tenant,
                        ptr,
                        exc,
                    )

    def batch_is_exist(self, keys: Sequence[str]) -> list[int]:
        """Check existence for a batch of keys, normalizing errors to ``0``."""
        key_list = list(keys)
        if not key_list:
            return []
        self._inc(exists_calls=1, exists_keys=len(key_list))
        if not self._inflight.acquire(timeout=self.config.timeout_s):
            self._inc(exists_errors=1)
            return [0] * len(key_list)
        try:
            store = self._require_store()
            raw = store.batch_is_exist(key_list)
            norm = _normalize_exists_list(raw, len(key_list))
            self._healthy = True
            self._inc(exists_hits=sum(norm))
            return norm
        except Exception as exc:
            self._healthy = False
            self._last_error = str(exc)
            self._inc(exists_errors=1)
            logger.warning("[MooncakePool:%s] batch_is_exist error: %s", self.tenant, exc)
            return [0] * len(key_list)
        finally:
            self._inflight.release()

    def put_batch(self, keys: Sequence[str], values: Sequence[bytes | bytearray | memoryview]) -> int:
        """Write a batch of byte payloads, normalizing return value to a single int."""
        key_list = list(keys)
        val_list = list(values)
        if len(key_list) != len(val_list):
            raise ValueError("keys and values length mismatch")
        if not key_list:
            return 0
        total_bytes = sum(len(v) for v in val_list)
        self._inc(put_calls=1, put_keys=len(key_list))
        if not self._inflight.acquire(timeout=self.config.timeout_s):
            self._inc(put_errors=1)
            return int(MooncakeErrorCode.RPC_TIMEOUT)
        try:
            store = self._require_store()
            raw = store.put_batch(key_list, val_list)
            rc = _normalize_batch_rc(raw)
            if rc == 0:
                self._healthy = True
                self._inc(put_bytes=total_bytes)
            else:
                self._inc(put_errors=1)
                self._last_error = f"put_batch rc={rc}"
            return rc
        except Exception as exc:
            self._healthy = False
            self._last_error = str(exc)
            self._inc(put_errors=1)
            logger.warning("[MooncakePool:%s] put_batch error: %s", self.tenant, exc)
            return int(MooncakeErrorCode.INTERNAL_ERROR)
        finally:
            self._inflight.release()

    def batch_put_from(
        self,
        keys: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
    ) -> int:
        """Zero-copy batch put from pre-registered buffer pointers."""
        key_list = list(keys)
        ptr_list = list(ptrs)
        size_list = list(sizes)
        if not (len(key_list) == len(ptr_list) == len(size_list)):
            raise ValueError("keys, ptrs, and sizes must have equal length")
        if not key_list:
            return 0
        total_bytes = sum(size_list)
        self._inc(put_calls=1, put_keys=len(key_list))
        if not self._inflight.acquire(timeout=self.config.timeout_s):
            self._inc(put_errors=1)
            return int(MooncakeErrorCode.RPC_TIMEOUT)
        try:
            store = self._require_store()
            raw = store.batch_put_from(key_list, ptr_list, size_list)
            rc = _normalize_batch_rc(raw)
            if rc == 0:
                self._healthy = True
                self._inc(put_bytes=total_bytes)
            else:
                self._inc(put_errors=1)
                self._last_error = f"batch_put_from rc={rc}"
            return rc
        except Exception as exc:
            self._healthy = False
            self._last_error = str(exc)
            self._inc(put_errors=1)
            logger.warning("[MooncakePool:%s] batch_put_from error: %s", self.tenant, exc)
            return int(MooncakeErrorCode.INTERNAL_ERROR)
        finally:
            self._inflight.release()

    def batch_get_into(
        self,
        keys: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
    ) -> list[int]:
        """Zero-copy batch get into pre-registered buffer pointers.

        Returns per-key byte counts (``> 0`` on hit) or negative error codes.
        """
        key_list = list(keys)
        ptr_list = list(ptrs)
        size_list = list(sizes)
        if not (len(key_list) == len(ptr_list) == len(size_list)):
            raise ValueError("keys, ptrs, and sizes must have equal length")
        if not key_list:
            return []
        self._inc(get_calls=1, get_keys=len(key_list))
        if not self._inflight.acquire(timeout=self.config.timeout_s):
            self._inc(get_errors=1)
            return [int(MooncakeErrorCode.RPC_TIMEOUT)] * len(key_list)
        try:
            store = self._require_store()
            raw = store.batch_get_into(key_list, ptr_list, size_list)
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
                self._inc(get_errors=1)
                return [int(MooncakeErrorCode.INTERNAL_ERROR)] * len(key_list)
            res = [int(x) for x in raw]
            hits = 0
            misses = 0
            errors = 0
            nbytes = 0
            for val in res:
                if val > 0:
                    hits += 1
                    nbytes += val
                elif val in _MISS_ERROR_CODES or val == 0:
                    misses += 1
                else:
                    errors += 1
            self._inc(get_hits=hits, get_misses=misses, get_bytes=nbytes, get_errors=errors)
            self._healthy = errors == 0
            return res
        except Exception as exc:
            self._healthy = False
            self._last_error = str(exc)
            self._inc(get_errors=1)
            logger.warning("[MooncakePool:%s] batch_get_into error: %s", self.tenant, exc)
            return [int(MooncakeErrorCode.INTERNAL_ERROR)] * len(key_list)
        finally:
            self._inflight.release()

    def close(self) -> None:
        """Unregister buffers, shut down executor, and close the Mooncake store."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for ptr in list(self._registered_ptrs):
                self.unregister_buffer(ptr)
            store = self._store
            self._store = None
            self._connected = False
            self._healthy = False

        self._executor.shutdown(wait=True)
        if store is not None and hasattr(store, "close"):
            try:
                store.close()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.debug("[MooncakePool:%s] store.close() ignored: %s", self.tenant, exc)


class DualPoolMooncakeBackend:
    """Dual-tenant Mooncake backend isolating ``block`` and ``swa`` pools."""

    def __init__(
        self,
        config: DualPoolConfig,
        *,
        block_client: MooncakePoolClient | None = None,
        swa_client: MooncakePoolClient | None = None,
        block_store_factory: Callable[[], Any] | None = None,
        swa_store_factory: Callable[[], Any] | None = None,
        acl_init_fn: Callable[[str, int], bool] | None = None,
        openssl_preload_fn: Callable[[], list[str]] | None = None,
    ) -> None:
        self.config = config
        self.block_client = block_client or MooncakePoolClient(
            config.block,
            store_factory=block_store_factory,
            acl_init_fn=acl_init_fn,
            openssl_preload_fn=openssl_preload_fn,
        )
        self.swa_client = swa_client or MooncakePoolClient(
            config.swa,
            store_factory=swa_store_factory,
            acl_init_fn=acl_init_fn,
            openssl_preload_fn=openssl_preload_fn,
        )
        if self.block_client is self.swa_client:
            raise ValueError("block_client and swa_client must be distinct instances")
        self._executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="mc-dual-pool",
        )
        self._closed = False
        self._created_at = time.monotonic()

    def __enter__(self) -> DualPoolMooncakeBackend:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def ready(self) -> bool:
        return (
            not self._closed
            and self.block_client.connected
            and self.swa_client.connected
        )

    def connect(self) -> None:
        """Connect both pools; roll back block pool if SWA setup fails."""
        if self._closed:
            raise RuntimeError("DualPoolMooncakeBackend is already closed")
        self.block_client.connect()
        try:
            self.swa_client.connect()
        except Exception:
            self.block_client.close()
            raise

    def register_buffer(self, ptr: int, size: int) -> bool:
        """Two-phase buffer registration across both pools with automatic rollback."""
        if self._closed:
            return False
        if not self.block_client.register_buffer(ptr, size):
            return False
        try:
            ok = self.swa_client.register_buffer(ptr, size)
        except Exception:
            self.block_client.unregister_buffer(ptr)
            raise
        if not ok:
            self.block_client.unregister_buffer(ptr)
            return False
        return True

    def unregister_buffer(self, ptr: int) -> None:
        self.block_client.unregister_buffer(ptr)
        self.swa_client.unregister_buffer(ptr)

    # ------------------------------------------------------------------
    # Explicit per-tenant operations
    # ------------------------------------------------------------------

    def exists_blocks(self, kv_keys: Sequence[str]) -> list[int]:
        return self.block_client.batch_is_exist(kv_keys)

    def exists_states(self, state_keys: Sequence[str]) -> list[int]:
        return self.swa_client.batch_is_exist(state_keys)

    def batch_exists_dual(
        self,
        kv_keys: Sequence[str],
        state_keys: Sequence[str],
    ) -> tuple[list[int], list[int]]:
        """Concurrently probe block and SWA existence across both isolated pools."""
        if not kv_keys and not state_keys:
            return [], []
        if not state_keys:
            return self.exists_blocks(kv_keys), []
        if not kv_keys:
            return [], self.exists_states(state_keys)

        f_blk = self._executor.submit(self.block_client.batch_is_exist, kv_keys)
        f_swa = self._executor.submit(self.swa_client.batch_is_exist, state_keys)
        wait([f_blk, f_swa])
        return f_blk.result(), f_swa.result()

    def batch_put_blocks(
        self,
        kv_keys: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
    ) -> int:
        return self.block_client.batch_put_from(kv_keys, ptrs, sizes)

    def batch_get_blocks(
        self,
        kv_keys: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
    ) -> list[int]:
        return self.block_client.batch_get_into(kv_keys, ptrs, sizes)

    def put_state(self, state_key: str, ptr: int, size: int) -> int:
        return self.swa_client.batch_put_from([state_key], [ptr], [size])

    def get_state(self, state_key: str, ptr: int, size: int) -> int:
        res = self.swa_client.batch_get_into([state_key], [ptr], [size])
        return res[0] if res else int(MooncakeErrorCode.INTERNAL_ERROR)

    def batch_put_dual(
        self,
        *,
        kv_keys: Sequence[str],
        kv_ptrs: Sequence[int],
        kv_sizes: Sequence[int],
        state_key: str | None = None,
        state_ptr: int | None = None,
        state_size: int | None = None,
    ) -> tuple[int, int]:
        """Concurrently write block KV chunks and optional boundary SWA state.

        Waits for both futures before returning so caller raw pointers stay valid
        for the full duration of native transfer calls.
        """
        has_kv = bool(kv_keys)
        has_state = state_key is not None and state_ptr is not None and state_size is not None
        if not has_kv and not has_state:
            return 0, 0
        if has_kv and not has_state:
            return self.batch_put_blocks(kv_keys, kv_ptrs, kv_sizes), 0
        if not has_kv and has_state:
            assert state_key is not None and state_ptr is not None and state_size is not None
            return 0, self.put_state(state_key, state_ptr, state_size)

        assert state_key is not None and state_ptr is not None and state_size is not None
        f_blk = self._executor.submit(self.batch_put_blocks, kv_keys, kv_ptrs, kv_sizes)
        f_swa = self._executor.submit(self.put_state, state_key, state_ptr, state_size)
        wait([f_blk, f_swa])
        return f_blk.result(), f_swa.result()

    def batch_get_dual(
        self,
        *,
        kv_keys: Sequence[str],
        kv_ptrs: Sequence[int],
        kv_sizes: Sequence[int],
        state_key: str | None = None,
        state_ptr: int | None = None,
        state_size: int | None = None,
    ) -> tuple[list[int], int]:
        """Concurrently read block KV chunks and optional boundary SWA state."""
        has_kv = bool(kv_keys)
        has_state = state_key is not None and state_ptr is not None and state_size is not None
        if not has_kv and not has_state:
            return [], 0
        if has_kv and not has_state:
            return self.batch_get_blocks(kv_keys, kv_ptrs, kv_sizes), 0
        if not has_kv and has_state:
            assert state_key is not None and state_ptr is not None and state_size is not None
            return [], self.get_state(state_key, state_ptr, state_size)

        assert state_key is not None and state_ptr is not None and state_size is not None
        f_blk = self._executor.submit(self.batch_get_blocks, kv_keys, kv_ptrs, kv_sizes)
        f_swa = self._executor.submit(self.get_state, state_key, state_ptr, state_size)
        wait([f_blk, f_swa])
        return f_blk.result(), f_swa.result()

    # ------------------------------------------------------------------
    # Key-routed unified convenience methods
    # ------------------------------------------------------------------

    def batch_is_exist(self, keys: Sequence[str]) -> list[int]:
        """Route mixed keys to block/swa pools and reassemble in caller order."""
        key_list = list(keys)
        if not key_list:
            return []
        blk_idx: list[int] = []
        blk_keys: list[str] = []
        swa_idx: list[int] = []
        swa_keys: list[str] = []
        for idx, k in enumerate(key_list):
            if is_swa_key(k):
                swa_idx.append(idx)
                swa_keys.append(k)
            else:
                blk_idx.append(idx)
                blk_keys.append(k)
        blk_res, swa_res = self.batch_exists_dual(blk_keys, swa_keys)
        out = [0] * len(key_list)
        for pos, val in zip(blk_idx, blk_res):
            out[pos] = val
        for pos, val in zip(swa_idx, swa_res):
            out[pos] = val
        return out

    def put_batch(
        self,
        keys: Sequence[str],
        values: Sequence[bytes | bytearray | memoryview],
    ) -> int:
        """Route mixed byte-payload writes to block/swa pools; return single int rc."""
        key_list = list(keys)
        val_list = list(values)
        if len(key_list) != len(val_list):
            raise ValueError("keys and values length mismatch")
        if not key_list:
            return 0
        blk_k: list[str] = []
        blk_v: list[bytes | bytearray | memoryview] = []
        swa_k: list[str] = []
        swa_v: list[bytes | bytearray | memoryview] = []
        for k, v in zip(key_list, val_list):
            if is_swa_key(k):
                swa_k.append(k)
                swa_v.append(v)
            else:
                blk_k.append(k)
                blk_v.append(v)

        futures = []
        if blk_k:
            futures.append(self._executor.submit(self.block_client.put_batch, blk_k, blk_v))
        if swa_k:
            futures.append(self._executor.submit(self.swa_client.put_batch, swa_k, swa_v))
        wait(futures)
        for fut in futures:
            rc = fut.result()
            if rc != 0:
                return rc
        return 0

    def stats(self) -> dict[str, dict[str, int]]:
        return {
            "block": self.block_client.stats(),
            "swa": self.swa_client.stats(),
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._executor.shutdown(wait=True)
        finally:
            self.block_client.close()
            self.swa_client.close()
