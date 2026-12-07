"""DeepInfer 双池 Mooncake 存储后端（主 KV 支持 DRAM / NoF SSD，SWA 为 DRAM）。

实现 ``store.py`` 中定义的 ``StorageBackend`` 协议，仅复用
``kvcm.backends.mooncake.client.StoreClient`` 的轻量连接生命周期
（``connect`` / ``close``），不接入 kvcm daemon、Ledger 或 ``KvOps`` bridge。

设计约束：
- 延迟导入：模块顶层不导入 ``mooncake``、``torch``、``kvcm.backends.mooncake``
  或任何 native 扩展，无 Mooncake wheel 的 CPU CI 环境可安全导入与单测。
- 可配 ``global_segment_size``：默认 ``0``（纯 client，不贡献本机 DRAM，避免
  worker 退出带走共享副本）；允许按需配置任意 ``>= 0`` 字节数（仅拒绝 ``< 0``），
  适用前提为本机内存富余、接受 worker 退出时本机副本失效且 block/SWA 两池
  segment 保持独立隔离。
- 按池存储介质与副本策略：
  - 主 KV（block）池支持 ``storage_media="dram"``（默认 ``replica_num=1,
    nof_replica_num=0``）与 ``storage_media="nof_ssd"``（默认 ``replica_num=0,
    nof_replica_num=1``，配合 ``USE_NOF`` 编译与 ``MasterService::MountNoFSegment``
    只落 NoF SSD 副本、不分配内存副本）。
  - SWA 池保持 ``storage_media="dram"``。
- 双池隔离：block 与 SWA 各自持有独立的 ``StoreClient``、执行线程池、在途并发闸
  和健康/降级状态，一侧故障或关闭不影响另一侧。
- Buffer 安全：在调用方线程复制/校验后再与后台 native 线程交互；同步调用返回
  （含超时或抛错）后，backend 绝不再访问调用方传入的 ``memoryview``。
"""

from __future__ import annotations

import enum
import logging
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, replace
from typing import Any, Callable
from urllib.parse import urlparse

from kvcm.engines.deepinfer.store import (
    DeepInferConfig,
    MooncakePoolConfig,
    StorageBackend,
    StorageError,
    StorageQuotaError,
    StorageUnavailableError,
)

logger = logging.getLogger(__name__)

# Worker 端默认纯客户端配置（不向池挂载本地 DRAM segment）；可通过
# MooncakeClientOptions.global_segment_size 显式覆盖为任意 >= 0 的值。
WORKER_GLOBAL_SEGMENT_SIZE: int = 0

STORAGE_MEDIA_DRAM: str = "dram"
STORAGE_MEDIA_NOF_SSD: str = "nof_ssd"
_ALLOWED_STORAGE_MEDIA: frozenset[str] = frozenset(
    {STORAGE_MEDIA_DRAM, STORAGE_MEDIA_NOF_SSD}
)

_ALLOWED_PROTOCOLS: frozenset[str] = frozenset(
    {"tcp", "rdma", "ascend", "efa", "cxi", "cxl", "nvlink"}
)

_ERRCODE_IN_MSG_RE = re.compile(r"(?:rc|err|code)\s*=\s*(-\d+)|\((-\d+)\)|,\s*(-\d+)\)")


class MooncakeErrorCode(enum.IntEnum):
    """Mooncake Store 错误码子集（对齐 ``mooncake-store/include/types.h``）。"""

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

_POOL_FULL_ERROR_CODES: frozenset[int] = frozenset(
    {
        MooncakeErrorCode.NO_AVAILABLE_HANDLE,
        MooncakeErrorCode.BUFFER_OVERFLOW,
        MooncakeErrorCode.TENANT_QUOTA_EXCEEDED,
    }
)

_CONNECTION_ERROR_CODES: frozenset[int] = frozenset(
    {
        MooncakeErrorCode.RPC_FAIL,
        MooncakeErrorCode.SEGMENT_NOT_FOUND,
        MooncakeErrorCode.CLIENT_NOT_FOUND,
        MooncakeErrorCode.ILLEGAL_CLIENT,
    }
)

_TRANSFER_ERROR_CODES: frozenset[int] = frozenset(
    {
        MooncakeErrorCode.TRANSFER_FAIL,
        MooncakeErrorCode.CHECKSUM_MISMATCH,
        MooncakeErrorCode.WRITE_FAIL,
        MooncakeErrorCode.LEASE_EXPIRED,
        MooncakeErrorCode.REPLICA_IS_NOT_READY,
        MooncakeErrorCode.INVALID_READ,
        MooncakeErrorCode.INVALID_WRITE,
    }
)


class MooncakeStorageError(StorageError):
    """DeepInfer Mooncake 存储后端统一异常基类。"""

    def __init__(
        self,
        message: str,
        *,
        pool: str = "",
        operation: str = "",
        error_code: int | None = None,
        key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.pool = pool
        self.operation = operation
        self.error_code = error_code
        self.key = key


class MooncakeDependencyError(MooncakeStorageError):
    """缺少 Mooncake 或相关原生依赖库（仅在连接时触发，不影响模块导入）。"""


class MooncakeUnsupportedFeatureError(MooncakeStorageError):
    """当前 Mooncake SDK/构建未启用所需特性（如缺少 USE_NOF / nof_replica_num）。"""


class MooncakeConnectionError(MooncakeStorageError, StorageUnavailableError):
    """连接失败、未连接或 Master 不可用。"""


class MooncakeTimeoutError(MooncakeStorageError, StorageUnavailableError):
    """连接或读写操作超时。"""


class MooncakePoolFullError(MooncakeStorageError, StorageQuotaError):
    """目标存储池空间或配额已满（背压信号，不丢推理请求）。"""


class MooncakeSizeMismatchError(MooncakeStorageError):
    """读取到的对象字节数与调用方目标 buffer 长度不一致。"""


class MooncakeTransferError(MooncakeStorageError):
    """数据面传输失败、租约过期或元数据存在但读回为空。"""


# 仅连接/超时/池满/传输/SDK 特性缺失类运行时故障允许在 degrade_on_error=True 时降级；
# 大小不符与参数/类型错误属于正确性契约违背，始终上抛。
_DEGRADABLE_ERRORS = (
    MooncakeDependencyError,
    MooncakeUnsupportedFeatureError,
    MooncakeConnectionError,
    MooncakeTimeoutError,
    MooncakePoolFullError,
    MooncakeTransferError,
)


def _check_positive_int(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _check_non_negative_int(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _check_positive_float(name: str, value: object) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value <= 0
    ):
        raise ValueError(f"{name} must be a positive number")


def _check_non_negative_float(name: str, value: object) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < 0
    ):
        raise ValueError(f"{name} must be a non-negative number")


def _check_trimmed_str(name: str, value: object, *, allow_empty: bool = False) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace")
    if not allow_empty and not value:
        raise ValueError(f"{name} must be a non-empty string")


def _normalize_host_port(addr: str) -> str:
    """将 host:port 规范化用于跨池冲突校验（小写 + 去尾斜杠）。"""
    return addr.strip().rstrip("/").lower()


def _has_explicit_port(endpoint: str) -> bool:
    """判断 local_hostname 是否显式携带了端口（支持 IPv4/hostname 与 [IPv6]:port）。"""
    ep = endpoint.strip()
    if ep.startswith("["):
        return "]:" in ep
    return ep.count(":") == 1


@dataclass(frozen=True)
class MooncakeClientOptions:
    """单池 Mooncake worker client 运行参数。

    - ``global_segment_size`` 默认 ``0``（纯 client，避免 worker 退出带走共享副本）；
      允许按需设为任意 ``>= 0``（本机内存富余、接受退出时本机副本失效且两池隔离时可用）。
    - ``protocol``：目标数据面为 RDMA/DMA（``rdma`` / ``ascend``）；``tcp`` 仅作
      单机冒烟或无 RDMA 时的退化基线。
    - ``storage_media``：
      - ``"dram"``（默认）：默认 ``replica_num=1, nof_replica_num=0``。
      - ``"nof_ssd"``：主 KV 池 NoF SSD 模式，默认 ``replica_num=0, nof_replica_num=1``
        （不分配内存副本，配合 ``USE_NOF`` 与 ``MasterService::MountNoFSegment``）。
    - ``fallback_to_dram_if_nof_unsupported``：当配置了 ``nof_replica_num > 0`` 但所装
      Mooncake SDK 的 ``ReplicateConfig`` 缺少 ``nof_replica_num`` 字段时，``False``（默认）
      抛 ``MooncakeUnsupportedFeatureError``，``True`` 则记录告警并受控回退到 DRAM 单副本写。
    """

    pool_name: str = "default"
    local_hostname: str = "127.0.0.1"
    protocol: str = "tcp"
    device_name: str = ""
    ascend_device: int = 0
    global_segment_size: int = WORKER_GLOBAL_SEGMENT_SIZE
    local_buffer_size: int = 64 * 1024 * 1024
    storage_media: str = STORAGE_MEDIA_DRAM
    replica_num: int | None = None
    nof_replica_num: int | None = None
    fallback_to_dram_if_nof_unsupported: bool = False
    operation_timeout_s: float = 10.0
    connect_timeout_s: float = 15.0
    close_drain_timeout_s: float = 5.0
    max_inflight: int = 4
    degrade_on_error: bool = False
    reconnect_backoff_s: float = 5.0
    ignore_existing: bool = False

    def __post_init__(self) -> None:
        _check_trimmed_str("pool_name", self.pool_name)
        _check_trimmed_str("local_hostname", self.local_hostname)
        _check_trimmed_str("protocol", self.protocol)
        _check_trimmed_str("device_name", self.device_name, allow_empty=True)
        _check_trimmed_str("storage_media", self.storage_media)
        if self.protocol not in _ALLOWED_PROTOCOLS:
            raise ValueError(
                f"protocol must be one of {sorted(_ALLOWED_PROTOCOLS)}, got {self.protocol!r}"
            )
        if self.storage_media not in _ALLOWED_STORAGE_MEDIA:
            raise ValueError(
                f"storage_media must be one of {sorted(_ALLOWED_STORAGE_MEDIA)}, "
                f"got {self.storage_media!r}"
            )
        _check_non_negative_int("ascend_device", self.ascend_device)
        _check_non_negative_int("global_segment_size", self.global_segment_size)
        _check_positive_int("local_buffer_size", self.local_buffer_size)
        if self.replica_num is not None:
            _check_non_negative_int("replica_num", self.replica_num)
        if self.nof_replica_num is not None:
            _check_non_negative_int("nof_replica_num", self.nof_replica_num)
        if not isinstance(self.fallback_to_dram_if_nof_unsupported, bool):
            raise ValueError("fallback_to_dram_if_nof_unsupported must be a bool")

        eff_mem = self.effective_replica_num
        eff_nof = self.effective_nof_replica_num
        if eff_mem + eff_nof <= 0:
            raise ValueError("at least one of replica_num or nof_replica_num must be > 0")
        if self.storage_media == STORAGE_MEDIA_DRAM and eff_nof > 0:
            raise ValueError(
                "storage_media='dram' cannot set nof_replica_num > 0; use storage_media='nof_ssd'"
            )
        if self.storage_media == STORAGE_MEDIA_NOF_SSD and eff_nof <= 0:
            raise ValueError("storage_media='nof_ssd' requires nof_replica_num > 0")

        _check_positive_float("operation_timeout_s", self.operation_timeout_s)
        _check_positive_float("connect_timeout_s", self.connect_timeout_s)
        _check_positive_float("close_drain_timeout_s", self.close_drain_timeout_s)
        _check_positive_int("max_inflight", self.max_inflight)
        _check_non_negative_float("reconnect_backoff_s", self.reconnect_backoff_s)
        if not isinstance(self.degrade_on_error, bool):
            raise ValueError("degrade_on_error must be a bool")
        if not isinstance(self.ignore_existing, bool):
            raise ValueError("ignore_existing must be a bool")

    @property
    def effective_replica_num(self) -> int:
        if self.replica_num is not None:
            return self.replica_num
        return 0 if self.storage_media == STORAGE_MEDIA_NOF_SSD else 1

    @property
    def effective_nof_replica_num(self) -> int:
        if self.nof_replica_num is not None:
            return self.nof_replica_num
        return 1 if self.storage_media == STORAGE_MEDIA_NOF_SSD else 0


@dataclass(frozen=True)
class DualMooncakeConfig:
    """block 与 SWA 双池的完整配置与隔离校验。

    - block（主 KV）池支持 ``storage_media="dram"`` 或 ``"nof_ssd"``。
    - SWA 池保持 ``storage_media="dram"``。
    """

    pools: DeepInferConfig
    block_options: MooncakeClientOptions = MooncakeClientOptions(pool_name="block")
    swa_options: MooncakeClientOptions = MooncakeClientOptions(pool_name="swa")
    block_admin_url: str = ""
    swa_admin_url: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.pools, DeepInferConfig):
            raise ValueError("pools must be a DeepInferConfig instance")
        if not isinstance(self.block_options, MooncakeClientOptions):
            raise ValueError("block_options must be a MooncakeClientOptions instance")
        if not isinstance(self.swa_options, MooncakeClientOptions):
            raise ValueError("swa_options must be a MooncakeClientOptions instance")
        _check_trimmed_str("block_admin_url", self.block_admin_url, allow_empty=True)
        _check_trimmed_str("swa_admin_url", self.swa_admin_url, allow_empty=True)

        if self.swa_options.storage_media != STORAGE_MEDIA_DRAM:
            raise ValueError(
                "SWA pool must use storage_media='dram' (NoF SSD is only for the primary block pool)"
            )

        # 规范化后再次校验 Master 地址隔离（防止大小写或尾部斜杠绕过）
        if _normalize_host_port(self.pools.block.master_address) == _normalize_host_port(
            self.pools.swa.master_address
        ):
            raise ValueError("block and SWA must use different master addresses")

        # 若使用集中式 metadata server（非 P2PHANDSHAKE，如 etcd/Redis/HTTP），两池必须隔离实例或命名空间
        b_meta = _normalize_host_port(self.pools.block.metadata_server)
        s_meta = _normalize_host_port(self.pools.swa.metadata_server)
        if b_meta != "p2phandshake" and b_meta == s_meta:
            raise ValueError(
                "block and SWA must use isolated metadata_server instances or namespaces "
                "when not using P2PHANDSHAKE"
            )

        # 若两路客户端均显式绑定了本地端口（ip:port），禁止同机端口冲突
        if (
            _has_explicit_port(self.block_options.local_hostname)
            and _has_explicit_port(self.swa_options.local_hostname)
            and _normalize_host_port(self.block_options.local_hostname)
            == _normalize_host_port(self.swa_options.local_hostname)
        ):
            raise ValueError(
                "block and SWA worker clients must not share the same explicit local_hostname port"
            )

        # 若配置了管理/metrics URL，两池管理端口也必须隔离
        if self.block_admin_url and self.swa_admin_url:
            if _normalize_url(self.block_admin_url) == _normalize_url(self.swa_admin_url):
                raise ValueError("block and SWA must use different admin/metrics URLs")


def _normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


@dataclass(frozen=True)
class PoolStats:
    """单池运行态统计快照。"""

    pool_name: str
    master_address: str
    storage_media: str
    global_segment_size: int
    connected: bool
    degraded: bool
    last_error: str | None
    puts: int
    put_errors: int
    nof_fallback_puts: int
    gets: int
    get_hits: int
    get_misses: int
    get_errors: int
    exists_calls: int
    exists_errors: int
    deletes: int
    delete_errors: int
    timeouts: int
    pool_full_errors: int
    degraded_ops: int
    reconnects: int


def _default_client_factory() -> Any:
    """延迟导入并构造轻量 ``StoreClient``（仅在真实 connect 时调用）。"""
    from kvcm.backends.mooncake.client import StoreClient

    return StoreClient()


def _build_replicate_config(
    *,
    pool: str,
    key: str,
    replica_num: int,
    nof_replica_num: int,
    fallback_to_dram_if_nof_unsupported: bool,
) -> tuple[Any | None, bool]:
    """按池策略构造 ``mooncake.store.ReplicateConfig``。

    返回 ``(config_or_none, fell_back_to_dram)``：
    - DRAM 模式（``nof_replica_num == 0``）且离线无 ``mooncake.store`` 时返回 ``(None, False)``；
    - NoF SSD 模式（``nof_replica_num > 0``）要求 ``ReplicateConfig`` 暴露 ``nof_replica_num``：
      若当前 SDK 缺失该字段或无 ``ReplicateConfig``，默认抛 ``MooncakeUnsupportedFeatureError``；
      开启 ``fallback_to_dram_if_nof_unsupported=True`` 时告警并受控回退为 DRAM 副本。
    """
    try:
        from mooncake.store import ReplicateConfig
    except ImportError as exc:
        if nof_replica_num == 0:
            return None, False
        if fallback_to_dram_if_nof_unsupported:
            logger.warning(
                "[%s] mooncake.store.ReplicateConfig unavailable for NoF SSD put "
                "(key=%r); falling back to default DRAM put",
                pool,
                key,
            )
            return None, True
        raise MooncakeUnsupportedFeatureError(
            f"[{pool}] storage_media='nof_ssd' requires mooncake.store.ReplicateConfig "
            f"with nof_replica_num support (build Mooncake with -DUSE_NOF=ON): {exc}",
            pool=pool,
            operation="put",
            key=key,
        ) from exc

    cfg = ReplicateConfig()
    if nof_replica_num > 0:
        if hasattr(cfg, "nof_replica_num"):
            cfg.replica_num = replica_num
            cfg.nof_replica_num = nof_replica_num
            return cfg, False
        if fallback_to_dram_if_nof_unsupported:
            fallback_mem = max(1, replica_num)
            logger.warning(
                "[%s] Mooncake SDK ReplicateConfig lacks 'nof_replica_num' "
                "(USE_NOF not enabled in wheel); falling back to DRAM replica_num=%d for key=%r",
                pool,
                fallback_mem,
                key,
            )
            cfg.replica_num = fallback_mem
            return cfg, True
        raise MooncakeUnsupportedFeatureError(
            f"[{pool}] installed Mooncake SDK ReplicateConfig does not support "
            f"'nof_replica_num' (rebuild Mooncake with -DUSE_NOF=ON, or use "
            f"storage_media='dram' / fallback_to_dram_if_nof_unsupported=True)",
            pool=pool,
            operation="put",
            key=key,
        )

    cfg.replica_num = replica_num
    if hasattr(cfg, "nof_replica_num"):
        cfg.nof_replica_num = 0
    return cfg, False


def _validate_key(key: object) -> str:
    if not isinstance(key, str) or not key:
        raise ValueError("key must be a non-empty string")
    if "\x00" in key:
        raise ValueError("key must not contain NUL bytes")
    return key


def _as_contiguous_readonly_bytes(source: object) -> bytes:
    """校验调用方写入 buffer 并立即复制到 backend 自持的不可变 bytes。"""
    created_view = False
    if not isinstance(source, memoryview):
        try:
            view = memoryview(source)  # type: ignore[arg-type]
            created_view = True
        except TypeError as exc:
            raise TypeError(
                f"source must be a contiguous memoryview/bytes-like object, got {type(source).__name__}"
            ) from exc
    else:
        view = source
    byte_view: memoryview | None = None
    try:
        if not view.c_contiguous:
            raise ValueError("source memoryview must be C-contiguous")
        byte_view = view.cast("B")
        if byte_view.nbytes <= 0:
            raise ValueError("source buffer must be non-empty")
        return byte_view.tobytes()
    finally:
        if byte_view is not None:
            byte_view.release()
        if created_view:
            view.release()


def _validate_writable_target(target: object) -> memoryview:
    """校验调用方接收 buffer：必须为可写、连续且非空的 memoryview。"""
    if not isinstance(target, memoryview):
        raise TypeError(f"target must be a writable memoryview, got {type(target).__name__}")
    if target.readonly:
        raise ValueError("target memoryview must be writable")
    if not target.c_contiguous:
        raise ValueError("target memoryview must be C-contiguous")
    byte_view = target.cast("B")
    if byte_view.nbytes <= 0:
        raise ValueError("target buffer must be non-empty")
    return byte_view


def _extract_error_code_from_exception(exc: BaseException) -> int | None:
    code = getattr(exc, "error_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    match = _ERRCODE_IN_MSG_RE.search(str(exc))
    if match is None:
        return None
    for group in match.groups():
        if group is not None:
            try:
                return int(group)
            except ValueError:
                return None
    return None


def _classify_error_code(
    rc: int,
    *,
    pool: str,
    operation: str,
    key: str | None = None,
    detail: str = "",
) -> MooncakeStorageError:
    suffix = f" ({detail})" if detail else ""
    key_part = f" key={key!r}" if key is not None else ""
    msg = f"[{pool}] {operation} failed rc={rc}{key_part}{suffix}"
    if rc == MooncakeErrorCode.RPC_TIMEOUT:
        return MooncakeTimeoutError(msg, pool=pool, operation=operation, error_code=rc, key=key)
    if rc in _POOL_FULL_ERROR_CODES:
        return MooncakePoolFullError(msg, pool=pool, operation=operation, error_code=rc, key=key)
    if rc in _CONNECTION_ERROR_CODES:
        return MooncakeConnectionError(msg, pool=pool, operation=operation, error_code=rc, key=key)
    if rc in _TRANSFER_ERROR_CODES:
        return MooncakeTransferError(msg, pool=pool, operation=operation, error_code=rc, key=key)
    return MooncakeStorageError(msg, pool=pool, operation=operation, error_code=rc, key=key)


def _wrap_exception(
    exc: BaseException,
    *,
    pool: str,
    operation: str,
    key: str | None = None,
) -> MooncakeStorageError:
    if isinstance(exc, MooncakeStorageError):
        return exc
    if isinstance(exc, (ImportError, ModuleNotFoundError)):
        return MooncakeDependencyError(
            f"[{pool}] {operation} missing dependency: {exc}",
            pool=pool,
            operation=operation,
            key=key,
        )
    if isinstance(exc, (TimeoutError, FutureTimeoutError)):
        return MooncakeTimeoutError(
            f"[{pool}] {operation} timed out: {exc}",
            pool=pool,
            operation=operation,
            error_code=MooncakeErrorCode.RPC_TIMEOUT,
            key=key,
        )
    if isinstance(exc, (ConnectionError, OSError)):
        return MooncakeConnectionError(
            f"[{pool}] {operation} connection error: {exc}",
            pool=pool,
            operation=operation,
            error_code=MooncakeErrorCode.RPC_FAIL,
            key=key,
        )
    rc = _extract_error_code_from_exception(exc)
    if rc is not None and rc < 0:
        return _classify_error_code(
            rc, pool=pool, operation=operation, key=key, detail=str(exc)
        )
    msg_lower = str(exc).lower()
    if "not connected" in msg_lower or "unreachable" in msg_lower or "setup failed" in msg_lower:
        return MooncakeConnectionError(
            f"[{pool}] {operation} failed: {exc}",
            pool=pool,
            operation=operation,
            error_code=rc,
            key=key,
        )
    if "timeout" in msg_lower or "timed out" in msg_lower:
        return MooncakeTimeoutError(
            f"[{pool}] {operation} timed out: {exc}",
            pool=pool,
            operation=operation,
            error_code=rc or MooncakeErrorCode.RPC_TIMEOUT,
            key=key,
        )
    return MooncakeStorageError(
        f"[{pool}] {operation} failed ({type(exc).__name__}): {exc}",
        pool=pool,
        operation=operation,
        error_code=rc,
        key=key,
    )


def _resolve_store(client: Any) -> Any:
    """获取底层 store 句柄：真实 ``StoreClient`` 走 ``_s()``，mock 可直接暴露方法。"""
    getter = getattr(client, "_s", None)
    if callable(getter):
        return getter()
    return client


def _native_put(
    client: Any,
    key: str,
    payload: bytes,
    *,
    pool: str,
    ignore_existing: bool,
    replica_num: int,
    nof_replica_num: int,
    fallback_to_dram_if_nof_unsupported: bool,
) -> bool:
    """执行底层 put，返回是否触发了 NoF->DRAM 受控回退。"""
    store = _resolve_store(client)
    put_fn = getattr(store, "put", None)
    if not callable(put_fn):
        raise MooncakeStorageError(
            f"[{pool}] underlying store does not provide put()",
            pool=pool,
            operation="put",
            key=key,
        )
    cfg, fell_back = _build_replicate_config(
        pool=pool,
        key=key,
        replica_num=replica_num,
        nof_replica_num=nof_replica_num,
        fallback_to_dram_if_nof_unsupported=fallback_to_dram_if_nof_unsupported,
    )
    if cfg is not None:
        try:
            rc = put_fn(key, payload, cfg)
        except TypeError as exc:
            if nof_replica_num > 0 and not fell_back:
                if fallback_to_dram_if_nof_unsupported:
                    logger.warning(
                        "[%s] store.put rejected ReplicateConfig (%s); "
                        "falling back to 2-arg DRAM put for key=%r",
                        pool,
                        exc,
                        key,
                    )
                    fell_back = True
                    rc = put_fn(key, payload)
                else:
                    raise MooncakeUnsupportedFeatureError(
                        f"[{pool}] underlying store.put() does not accept ReplicateConfig "
                        f"required for nof_replica_num={nof_replica_num}: {exc}",
                        pool=pool,
                        operation="put",
                        key=key,
                    ) from exc
            else:
                rc = put_fn(key, payload)
    else:
        rc = put_fn(key, payload)

    if rc is None or rc == 0:
        return fell_back
    if isinstance(rc, int) and not isinstance(rc, bool):
        if rc == MooncakeErrorCode.OBJECT_ALREADY_EXISTS and ignore_existing:
            return fell_back
        raise _classify_error_code(rc, pool=pool, operation="put", key=key)
    raise MooncakeStorageError(
        f"[{pool}] put returned unexpected result {rc!r}",
        pool=pool,
        operation="put",
        key=key,
    )


def _native_exists(client: Any, key: str, *, pool: str) -> bool:
    store = _resolve_store(client)
    single_fn = getattr(store, "is_exist", None)
    if callable(single_fn):
        raw = single_fn(key)
        if raw is True or raw == 1:
            return True
        if raw is False or raw == 0:
            return False
        if isinstance(raw, int) and not isinstance(raw, bool):
            raise _classify_error_code(raw, pool=pool, operation="exists", key=key)
        raise MooncakeStorageError(
            f"[{pool}] is_exist returned unexpected value {raw!r}",
            pool=pool,
            operation="exists",
            key=key,
        )

    client_exist = getattr(client, "is_exist", None)
    if callable(client_exist):
        res = list(client_exist([key]))
        if len(res) != 1:
            raise MooncakeStorageError(
                f"[{pool}] is_exist size mismatch: expected 1, got {len(res)}",
                pool=pool,
                operation="exists",
                key=key,
            )
        return bool(res[0])

    batch_fn = getattr(store, "batch_is_exist", None)
    if callable(batch_fn):
        raw_list = list(batch_fn([key]))
        if len(raw_list) != 1:
            raise MooncakeStorageError(
                f"[{pool}] batch_is_exist size mismatch: expected 1, got {len(raw_list)}",
                pool=pool,
                operation="exists",
                key=key,
            )
        val = raw_list[0]
        if val is True or val == 1:
            return True
        if val is False or val == 0:
            return False
        if isinstance(val, int) and not isinstance(val, bool):
            raise _classify_error_code(val, pool=pool, operation="exists", key=key)
        raise MooncakeStorageError(
            f"[{pool}] batch_is_exist returned unexpected code {val!r}",
            pool=pool,
            operation="exists",
            key=key,
        )

    raise MooncakeStorageError(
        f"[{pool}] underlying store does not provide is_exist/batch_is_exist",
        pool=pool,
        operation="exists",
        key=key,
    )


def _probe_after_empty_get(client: Any, store: Any, key: str, *, pool: str) -> bool:
    """区分 Mooncake get 返回空字节时的「明确 miss」与「RPC/传输故障」。

    返回 ``False`` 表示明确确认对象不存在；否则抛出对应 ``MooncakeStorageError``。
    """
    get_size_fn = getattr(store, "get_size", None)
    if callable(get_size_fn):
        size = get_size_fn(key)
        if isinstance(size, int) and not isinstance(size, bool):
            if size in _MISS_ERROR_CODES:
                return False
            if size < 0:
                raise _classify_error_code(
                    size, pool=pool, operation="get_into", key=key, detail="get_size probe"
                )
            raise MooncakeTransferError(
                f"[{pool}] get_into returned empty payload while master reports size={size} key={key!r}",
                pool=pool,
                operation="get_into",
                error_code=MooncakeErrorCode.TRANSFER_FAIL,
                key=key,
            )

    exists = _native_exists(client, key, pool=pool)
    if not exists:
        return False
    raise MooncakeTransferError(
        f"[{pool}] get_into returned empty payload while object exists on master key={key!r}",
        pool=pool,
        operation="get_into",
        error_code=MooncakeErrorCode.TRANSFER_FAIL,
        key=key,
    )


def _native_get_bytes(
    client: Any,
    key: str,
    expected_size: int,
    *,
    pool: str,
) -> bytes | None:
    """在后台线程中读取对象到 backend 自持的 bytes。

    - 明确 miss 返回 ``None``；
    - 大小不符直接抛 ``MooncakeSizeMismatchError``（避免拷贝无关大数据）；
    - RPC/Master/传输异常抛对应 ``MooncakeStorageError``。
    """
    store = _resolve_store(client)
    raw_bytes: bytes | None = None

    get_buffer_fn = getattr(store, "get_buffer", None)
    if callable(get_buffer_fn):
        buf = get_buffer_fn(key)
        if buf is not None:
            raw_view = None
            byte_view = None
            try:
                raw_view = memoryview(buf)
                byte_view = raw_view.cast("B")
                actual_size = byte_view.nbytes
                if actual_size > 0:
                    if actual_size != expected_size:
                        raise MooncakeSizeMismatchError(
                            f"[{pool}] get_into size mismatch for key={key!r}: "
                            f"expected {expected_size} bytes, got {actual_size} bytes",
                            pool=pool,
                            operation="get_into",
                            key=key,
                        )
                    raw_bytes = byte_view.tobytes()
            finally:
                if byte_view is not None:
                    byte_view.release()
                if raw_view is not None:
                    raw_view.release()
                release = getattr(buf, "close", None)
                if callable(release):
                    try:
                        release()
                    except Exception:
                        pass
    else:
        get_fn = getattr(store, "get", None)
        if not callable(get_fn):
            raise MooncakeStorageError(
                f"[{pool}] underlying store does not provide get_buffer() or get()",
                pool=pool,
                operation="get_into",
                key=key,
            )
        data = get_fn(key)
        if data is not None and len(data) > 0:
            actual_size = len(data)
            if actual_size != expected_size:
                raise MooncakeSizeMismatchError(
                    f"[{pool}] get_into size mismatch for key={key!r}: "
                    f"expected {expected_size} bytes, got {actual_size} bytes",
                    pool=pool,
                    operation="get_into",
                    key=key,
                )
            raw_bytes = bytes(data)

    if raw_bytes is not None:
        return raw_bytes

    # 返回 None 或空字节：必须向 Master 二次核验，严禁把 Master 断连/传输失败静默当成 miss。
    _probe_after_empty_get(client, store, key, pool=pool)
    return None


def _native_delete(client: Any, key: str, *, force: bool, pool: str) -> bool:
    """删除单个对象；成功返回 True，对象本就不存在返回 False，其余抛错。"""
    store = _resolve_store(client)
    remove_fn = getattr(store, "remove", None)
    if callable(remove_fn):
        try:
            rc = remove_fn(key, force=force)
        except TypeError:
            try:
                rc = remove_fn(key, force)
            except TypeError:
                if force and callable(getattr(store, "batch_remove", None)):
                    rc = list(store.batch_remove([key], force))[0]
                else:
                    rc = remove_fn(key)
        if rc == 0:
            return True
        if rc in _MISS_ERROR_CODES:
            return False
        if isinstance(rc, int) and not isinstance(rc, bool):
            raise _classify_error_code(rc, pool=pool, operation="delete", key=key)
        raise MooncakeStorageError(
            f"[{pool}] remove returned unexpected result {rc!r}",
            pool=pool,
            operation="delete",
            key=key,
        )

    batch_remove_fn = getattr(store, "batch_remove", None)
    if callable(batch_remove_fn):
        raw_list = list(batch_remove_fn([key], force))
        if len(raw_list) != 1:
            raise MooncakeStorageError(
                f"[{pool}] batch_remove size mismatch: expected 1, got {len(raw_list)}",
                pool=pool,
                operation="delete",
                key=key,
            )
        rc = raw_list[0]
        if rc == 0:
            return True
        if rc in _MISS_ERROR_CODES:
            return False
        if isinstance(rc, int) and not isinstance(rc, bool):
            raise _classify_error_code(rc, pool=pool, operation="delete", key=key)
        raise MooncakeStorageError(
            f"[{pool}] batch_remove returned unexpected result {rc!r}",
            pool=pool,
            operation="delete",
            key=key,
        )

    client_batch_remove = getattr(client, "batch_remove", None)
    if callable(client_batch_remove):
        client_batch_remove([key], force=force)
        return True

    raise MooncakeStorageError(
        f"[{pool}] underlying store does not provide remove()/batch_remove()",
        pool=pool,
        operation="delete",
        key=key,
    )


class MooncakeStorageBackend(StorageBackend):
    """单池 Mooncake ``StorageBackend`` 实现（支持 DRAM / NoF SSD，默认 ``global_segment_size=0``）。"""

    def __init__(
        self,
        pool_config: MooncakePoolConfig,
        options: MooncakeClientOptions | None = None,
        *,
        client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(pool_config, MooncakePoolConfig):
            raise ValueError("pool_config must be a MooncakePoolConfig instance")
        self._pool_config = pool_config
        resolved_options = (
            options
            if options is not None
            else MooncakeClientOptions(global_segment_size=pool_config.global_segment_size)
        )
        if pool_config.global_segment_size > 0:
            if resolved_options.global_segment_size == 0:
                resolved_options = replace(
                    resolved_options,
                    global_segment_size=pool_config.global_segment_size,
                )
            elif resolved_options.global_segment_size != pool_config.global_segment_size:
                raise ValueError(
                    f"conflicting global_segment_size between pool_config "
                    f"({pool_config.global_segment_size}) and options "
                    f"({resolved_options.global_segment_size})"
                )
        self._options = resolved_options
        self._client_factory = client_factory or _default_client_factory
        self._clock = clock or time.monotonic

        self._state_lock = threading.RLock()
        self._client: Any | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._inflight_sem = threading.BoundedSemaphore(self._options.max_inflight)
        self._closed = False
        self._degraded = False
        self._degraded_since: float | None = None
        self._last_error: str | None = None

        # 运行态计数
        self._puts = 0
        self._put_errors = 0
        self._nof_fallback_puts = 0
        self._gets = 0
        self._get_hits = 0
        self._get_misses = 0
        self._get_errors = 0
        self._exists_calls = 0
        self._exists_errors = 0
        self._deletes = 0
        self._delete_errors = 0
        self._timeouts = 0
        self._pool_full_errors = 0
        self._degraded_ops = 0
        self._reconnects = 0

    @property
    def pool_config(self) -> MooncakePoolConfig:
        return self._pool_config

    @property
    def options(self) -> MooncakeClientOptions:
        return self._options

    @property
    def pool_name(self) -> str:
        return self._options.pool_name

    @property
    def is_connected(self) -> bool:
        with self._state_lock:
            return self._client is not None and not self._closed

    @property
    def is_degraded(self) -> bool:
        with self._state_lock:
            return self._degraded

    def stats(self) -> PoolStats:
        with self._state_lock:
            return PoolStats(
                pool_name=self._options.pool_name,
                master_address=self._pool_config.master_address,
                storage_media=self._options.storage_media,
                global_segment_size=self._options.global_segment_size,
                connected=self._client is not None and not self._closed,
                degraded=self._degraded,
                last_error=self._last_error,
                puts=self._puts,
                put_errors=self._put_errors,
                nof_fallback_puts=self._nof_fallback_puts,
                gets=self._gets,
                get_hits=self._get_hits,
                get_misses=self._get_misses,
                get_errors=self._get_errors,
                exists_calls=self._exists_calls,
                exists_errors=self._exists_errors,
                deletes=self._deletes,
                delete_errors=self._delete_errors,
                timeouts=self._timeouts,
                pool_full_errors=self._pool_full_errors,
                degraded_ops=self._degraded_ops,
                reconnects=self._reconnects,
            )

    def __enter__(self) -> MooncakeStorageBackend:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 连接生命周期（仅复用 StoreClient.connect / close）
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """连接本池 Master（默认 ``global_segment_size=0``，允许配置任意 ``>= 0``）。"""
        with self._state_lock:
            if self._client is not None and not self._closed:
                return
            self._closed = False
            executor = self._ensure_executor_locked()

        try:
            client = self._client_factory()
        except BaseException as exc:
            err = _wrap_exception(exc, pool=self.pool_name, operation="connect")
            self._mark_degraded(err)
            raise err from exc

        connect_kwargs = {
            "local_hostname": self._options.local_hostname,
            "master_server_address": self._pool_config.master_address,
            "metadata_server": self._pool_config.metadata_server,
            "global_segment_size": self._options.global_segment_size,
            "local_buffer_size": self._options.local_buffer_size,
            "protocol": self._options.protocol,
            "device_name": self._options.device_name,
            "ascend_device": self._options.ascend_device,
        }

        fut: Future[None] = executor.submit(client.connect, **connect_kwargs)
        try:
            fut.result(timeout=self._options.connect_timeout_s)
        except BaseException as exc:
            # connect 超时时后台线程可能仍在 setup；仅在已完成时安全 close。
            if fut.done():
                try:
                    client.close()
                except Exception:
                    pass
            err = _wrap_exception(exc, pool=self.pool_name, operation="connect")
            self._mark_degraded(err)
            raise err from exc

        with self._state_lock:
            if self._closed:
                try:
                    client.close()
                except Exception:
                    pass
                raise MooncakeConnectionError(
                    f"[{self.pool_name}] backend was closed during connect",
                    pool=self.pool_name,
                    operation="connect",
                )
            self._client = client
            self._degraded = False
            self._degraded_since = None
            self._last_error = None

    def reconnect(self) -> None:
        """安全关闭旧连接并重新连接本池 Master。"""
        self.close()
        with self._state_lock:
            self._closed = False
            self._reconnects += 1
        self.connect()

    def close(self) -> bool:
        """先排空在途 native I/O，再安全关闭 ``StoreClient``。

        返回 ``True`` 表示所有在途线程已排空并完成关闭；返回 ``False`` 表示有
        native 调用卡死超时，为防与在途 RPC 竞态崩溃，本次跳过 ``client.close()``。
        """
        with self._state_lock:
            self._closed = True
            client = self._client
            executor = self._executor
            self._client = None
            self._executor = None

        drained = True
        if executor is not None:
            drained = self._drain_executor(executor, self._options.close_drain_timeout_s)

        if client is not None:
            if drained:
                try:
                    client.close()
                except Exception as exc:
                    logger.warning(
                        "[%s] StoreClient.close() raised during shutdown: %s",
                        self.pool_name,
                        exc,
                    )
            else:
                logger.warning(
                    "[%s] skipped StoreClient.close() because in-flight native calls "
                    "did not drain within %.2fs",
                    self.pool_name,
                    self._options.close_drain_timeout_s,
                )
        return drained

    def health_check(self) -> bool:
        """探测本池连接健康状态（不抛异常）。"""
        with self._state_lock:
            client = self._client
            executor = self._executor
            if client is None or executor is None or self._closed:
                return False

        def _check() -> bool:
            store = _resolve_store(client)
            hc = getattr(store, "health_check", None)
            if callable(hc):
                return hc() == 0
            # 老版本无 health_check：用轻量 exists 探测 Master 可达性
            _native_exists(client, "__deepinfer_healthcheck__", pool=self.pool_name)
            return True

        try:
            healthy = self._submit_and_wait(_check, operation="health_check", key=None)
            if healthy:
                with self._state_lock:
                    self._degraded = False
                    self._degraded_since = None
                    self._last_error = None
            else:
                self._mark_degraded(
                    MooncakeConnectionError(
                        f"[{self.pool_name}] master health_check reported unhealthy",
                        pool=self.pool_name,
                        operation="health_check",
                    )
                )
            return bool(healthy)
        except Exception as exc:
            self._mark_degraded(
                _wrap_exception(exc, pool=self.pool_name, operation="health_check")
            )
            return False

    # ------------------------------------------------------------------
    # StorageBackend 协议实现 + delete
    # ------------------------------------------------------------------

    def put(self, key: str, source: memoryview) -> None:
        key = _validate_key(key)
        # 在调用方线程即刻复制为不可变 bytes，超时返回后绝不再触碰调用方 buffer。
        payload = _as_contiguous_readonly_bytes(source)

        with self._state_lock:
            self._puts += 1
        if self._should_short_circuit_degraded():
            self._record_degraded_op()
            return

        try:
            client = self._require_client("put", key=key)
            fell_back = self._submit_and_wait(
                lambda: _native_put(
                    client,
                    key,
                    payload,
                    pool=self.pool_name,
                    ignore_existing=self._options.ignore_existing,
                    replica_num=self._options.effective_replica_num,
                    nof_replica_num=self._options.effective_nof_replica_num,
                    fallback_to_dram_if_nof_unsupported=(
                        self._options.fallback_to_dram_if_nof_unsupported
                    ),
                ),
                operation="put",
                key=key,
            )
            if fell_back:
                with self._state_lock:
                    self._nof_fallback_puts += 1
            self._clear_degraded()
        except MooncakeStorageError as exc:
            self._handle_error("put", exc)
            if self._can_degrade(exc):
                self._record_degraded_op()
                return
            raise

    def get_into(self, key: str, target: memoryview) -> bool:
        key = _validate_key(key)
        target_bytes = _validate_writable_target(target)
        try:
            expected_size = target_bytes.nbytes

            with self._state_lock:
                self._gets += 1
            if self._should_short_circuit_degraded():
                self._record_degraded_op()
                return False

            try:
                client = self._require_client("get_into", key=key)
                data = self._submit_and_wait(
                    lambda: _native_get_bytes(client, key, expected_size, pool=self.pool_name),
                    operation="get_into",
                    key=key,
                )
                self._clear_degraded()
            except MooncakeStorageError as exc:
                self._handle_error("get_into", exc)
                if self._can_degrade(exc):
                    self._record_degraded_op()
                    return False
                raise

            if data is None:
                with self._state_lock:
                    self._get_misses += 1
                return False

            if len(data) != expected_size:
                err = MooncakeSizeMismatchError(
                    f"[{self.pool_name}] get_into size mismatch for key={key!r}: "
                    f"expected {expected_size} bytes, got {len(data)} bytes",
                    pool=self.pool_name,
                    operation="get_into",
                    key=key,
                )
                self._handle_error("get_into", err)
                raise err

            target_bytes[:] = data
            with self._state_lock:
                self._get_hits += 1
            return True
        finally:
            target_bytes.release()

    def exists(self, key: str) -> bool:
        key = _validate_key(key)

        with self._state_lock:
            self._exists_calls += 1
        if self._should_short_circuit_degraded():
            self._record_degraded_op()
            return False

        try:
            client = self._require_client("exists", key=key)
            found = self._submit_and_wait(
                lambda: _native_exists(client, key, pool=self.pool_name),
                operation="exists",
                key=key,
            )
            self._clear_degraded()
            return bool(found)
        except MooncakeStorageError as exc:
            self._handle_error("exists", exc)
            if self._can_degrade(exc):
                self._record_degraded_op()
                return False
            raise

    def delete(self, key: str, *, force: bool = False) -> bool:
        """删除单个对象；已删除返回 True，明确不存在返回 False，其余抛错或按配置降级。"""
        key = _validate_key(key)
        if not isinstance(force, bool):
            raise ValueError("force must be a bool")

        with self._state_lock:
            self._deletes += 1
        if self._should_short_circuit_degraded():
            self._record_degraded_op()
            return False

        try:
            client = self._require_client("delete", key=key)
            removed = self._submit_and_wait(
                lambda: _native_delete(client, key, force=force, pool=self.pool_name),
                operation="delete",
                key=key,
            )
            self._clear_degraded()
            return bool(removed)
        except MooncakeStorageError as exc:
            self._handle_error("delete", exc)
            if self._can_degrade(exc):
                self._record_degraded_op()
                return False
            raise

    # ------------------------------------------------------------------
    # 内部执行、并发闸与降级辅助
    # ------------------------------------------------------------------

    def _ensure_executor_locked(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._options.max_inflight,
                thread_name_prefix=f"deepinfer-mc-{self._options.pool_name}",
            )
        return self._executor

    def _require_client(self, operation: str, *, key: str | None = None) -> Any:
        with self._state_lock:
            if self._closed or self._client is None:
                raise MooncakeConnectionError(
                    f"[{self.pool_name}] {operation} called while not connected",
                    pool=self.pool_name,
                    operation=operation,
                    key=key,
                )
            return self._client

    def _submit_and_wait(
        self,
        fn: Callable[[], Any],
        *,
        operation: str,
        key: str | None,
    ) -> Any:
        timeout = self._options.operation_timeout_s
        if not self._inflight_sem.acquire(timeout=timeout):
            raise MooncakeTimeoutError(
                f"[{self.pool_name}] {operation} timed out waiting for inflight slot "
                f"(max_inflight={self._options.max_inflight}, timeout={timeout}s)",
                pool=self.pool_name,
                operation=operation,
                error_code=MooncakeErrorCode.RPC_TIMEOUT,
                key=key,
            )
        try:
            with self._state_lock:
                executor = self._executor
                if executor is None or self._closed:
                    raise MooncakeConnectionError(
                        f"[{self.pool_name}] {operation} rejected: backend closed",
                        pool=self.pool_name,
                        operation=operation,
                        key=key,
                    )
                fut = executor.submit(fn)
            try:
                return fut.result(timeout=timeout)
            except BaseException as exc:
                raise _wrap_exception(
                    exc, pool=self.pool_name, operation=operation, key=key
                ) from exc
        finally:
            self._inflight_sem.release()

    def _drain_executor(self, executor: ThreadPoolExecutor, timeout_s: float) -> bool:
        done = threading.Event()

        def _shutdown() -> None:
            try:
                executor.shutdown(wait=True)
            finally:
                done.set()

        t = threading.Thread(
            target=_shutdown,
            name=f"deepinfer-mc-drain-{self.pool_name}",
            daemon=True,
        )
        t.start()
        return done.wait(timeout=timeout_s)

    def _should_short_circuit_degraded(self) -> bool:
        if not self._options.degrade_on_error:
            return False
        with self._state_lock:
            if not self._degraded or self._degraded_since is None:
                return False
            if self._options.reconnect_backoff_s <= 0:
                return False
            return (self._clock() - self._degraded_since) < self._options.reconnect_backoff_s

    def _can_degrade(self, exc: MooncakeStorageError) -> bool:
        return self._options.degrade_on_error and isinstance(exc, _DEGRADABLE_ERRORS)

    def _mark_degraded(self, exc: MooncakeStorageError) -> None:
        with self._state_lock:
            self._degraded = True
            self._degraded_since = self._clock()
            self._last_error = str(exc)

    def _clear_degraded(self) -> None:
        with self._state_lock:
            if self._degraded:
                self._degraded = False
                self._degraded_since = None
                self._last_error = None

    def _record_degraded_op(self) -> None:
        with self._state_lock:
            self._degraded_ops += 1

    def _handle_error(self, operation: str, exc: MooncakeStorageError) -> None:
        with self._state_lock:
            if operation == "put":
                self._put_errors += 1
            elif operation == "get_into":
                self._get_errors += 1
            elif operation == "exists":
                self._exists_errors += 1
            elif operation == "delete":
                self._delete_errors += 1

            if isinstance(exc, MooncakeTimeoutError):
                self._timeouts += 1
            if isinstance(exc, MooncakePoolFullError):
                self._pool_full_errors += 1

            # 仅在连接/超时/依赖不可用时置位降级退避窗口；单次池满或大小不符不短路整个池。
            if isinstance(
                exc,
                (MooncakeConnectionError, MooncakeTimeoutError, MooncakeDependencyError),
            ):
                self._degraded = True
                self._degraded_since = self._clock()
                self._last_error = str(exc)
            else:
                self._last_error = str(exc)

        logger.warning("[%s] %s error: %s", self.pool_name, operation, exc)


class DualMooncakeStorage:
    """管理相互独立的 block 与 SWA 两套 ``MooncakeStorageBackend``。

    两池分别持独立 ``StoreClient``、独立执行线程池与独立降级状态：
    一池 Master 宕机或关闭不会阻塞或破坏另一池的读写。
    """

    def __init__(
        self,
        config: DualMooncakeConfig,
        *,
        block_client_factory: Callable[[], Any] | None = None,
        swa_client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(config, DualMooncakeConfig):
            raise ValueError("config must be a DualMooncakeConfig instance")
        self._config = config
        self._block = MooncakeStorageBackend(
            config.pools.block,
            config.block_options,
            client_factory=block_client_factory,
            clock=clock,
        )
        self._swa = MooncakeStorageBackend(
            config.pools.swa,
            config.swa_options,
            client_factory=swa_client_factory,
            clock=clock,
        )

    @classmethod
    def from_deepinfer_config(
        cls,
        pools: DeepInferConfig,
        *,
        block_options: MooncakeClientOptions | None = None,
        swa_options: MooncakeClientOptions | None = None,
        block_admin_url: str = "",
        swa_admin_url: str = "",
        block_client_factory: Callable[[], Any] | None = None,
        swa_client_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> DualMooncakeStorage:
        cfg = DualMooncakeConfig(
            pools=pools,
            block_options=block_options or MooncakeClientOptions(pool_name="block"),
            swa_options=swa_options or MooncakeClientOptions(pool_name="swa"),
            block_admin_url=block_admin_url,
            swa_admin_url=swa_admin_url,
        )
        return cls(
            cfg,
            block_client_factory=block_client_factory,
            swa_client_factory=swa_client_factory,
            clock=clock,
        )

    @property
    def config(self) -> DualMooncakeConfig:
        return self._config

    @property
    def block(self) -> MooncakeStorageBackend:
        return self._block

    @property
    def swa(self) -> MooncakeStorageBackend:
        return self._swa

    def connect_all(self, *, allow_partial: bool = False) -> dict[str, Exception | None]:
        """分别连接 block 与 SWA 两池。

        ``allow_partial=False`` 时任一池失败将回滚已连接池并抛错；
        ``allow_partial=True`` 时保留健康池连接，返回 ``{"block": err|None, "swa": err|None}``。
        """
        errors: dict[str, Exception | None] = {"block": None, "swa": None}
        for name, backend in (("block", self._block), ("swa", self._swa)):
            try:
                backend.connect()
            except Exception as exc:
                errors[name] = exc
                if not allow_partial:
                    self.close_all()
                    raise
        return errors

    def close_all(self) -> dict[str, bool]:
        """分别安全关闭两池；即使一池关闭异常也确保另一池完成收尾。"""
        results: dict[str, bool] = {}
        for name, backend in (("block", self._block), ("swa", self._swa)):
            try:
                results[name] = backend.close()
            except Exception as exc:
                logger.warning("[%s] close_all error: %s", name, exc)
                results[name] = False
        return results

    def stats(self) -> dict[str, PoolStats]:
        return {"block": self._block.stats(), "swa": self._swa.stats()}

    def __enter__(self) -> DualMooncakeStorage:
        self.connect_all(allow_partial=False)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close_all()
