"""DeepInfer 引擎侧双池（block KV + SWA KV）存储核心与状态机。

不加载 kvcm 运行时、Mooncake Python 绑定或 NPU SDK；仅使用 Python 标准库，
供离线单测、Phase 1B（Mooncake 真实后端）与 Phase 1C（引擎薄适配/staging）复用。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor, ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import Enum
import hashlib
import logging
import struct
import threading
from typing import TypeAlias, TypeVar
from urllib.parse import quote

logger = logging.getLogger(__name__)

# DeepInfer 原生 block page 与 SWA checkpoint / bounded replay 对齐粒度（逻辑 token 数）。
PAGE_SIZE: int = 128
KEY_SCHEMA_VERSION: str = "v1"
DEFAULT_SHARED_SCOPE: str = "shared"
KIND_BLOCK: str = "block"
KIND_SWA: str = "swa"

BufferLike: TypeAlias = bytes | bytearray | memoryview
BufferFactory: TypeAlias = Callable[[int, str, int], bytearray | memoryview]
SwaBufferFactory: TypeAlias = Callable[[int, str, int], bytearray | memoryview]
FaultHook: TypeAlias = Callable[[str], Exception | None]

_T1 = TypeVar("_T1")
_T2 = TypeVar("_T2")

_PREFIX_ROOT_DOMAIN = b"deepinfer:prefix:v1\0"
_BLOCK_PAGE_DOMAIN = b"deepinfer:block:v1\0"
_SWA_CHECKPOINT_DOMAIN = b"deepinfer:swa:v1\0"
_LAYOUT_DOMAIN = b"deepinfer:layout:v1\0"
_REVISION_EXTRA_DOMAIN = b"deepinfer:rev-extra:v1\0"


# ---------------------------------------------------------------------------
# 校验与编码辅助
# ---------------------------------------------------------------------------


def _validate_non_empty_trimmed(name: str, value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty, trimmed string")
    return value


def _validate_optional_trimmed(name: str, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"{name} must be None or a trimmed string")
    return value if value else None


def _validate_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_non_negative_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _encode_key_segment(value: str) -> str:
    # Python 3.7+ 的 urllib.parse.quote 遵循 RFC 3986，始终把 "~" 视为安全字符；
    # 显式转义 "~"，保证 revision_segment 使用 "~" 拼接附加哈希时单射无碰撞。
    return quote(value, safe="-._").replace("~", "%7E")


def _as_contiguous_bytes_view(buf: object, *, writable: bool) -> memoryview:
    try:
        mv = memoryview(buf)  # type: ignore[arg-type]
    except TypeError as exc:
        raise TypeError("buffer must support the buffer protocol") from exc
    if not mv.c_contiguous:
        raise ValueError("buffer must be C-contiguous")
    if writable and mv.readonly:
        raise TypeError("target buffer must be writable")
    return mv.cast("B")


# ---------------------------------------------------------------------------
# 存储异常层级
# ---------------------------------------------------------------------------


class StorageError(RuntimeError):
    """存储后端错误基类（超时、传输失败、尺寸不符、配额不足等）。"""


class StorageSizeMismatchError(StorageError):
    """读取对象字节数与调用方目标 buffer 长度不符。"""

    def __init__(self, key: str, expected_bytes: int, actual_bytes: int) -> None:
        self.key = key
        self.expected_bytes = expected_bytes
        self.actual_bytes = actual_bytes
        super().__init__(
            f"size mismatch for key {key!r}: expected {expected_bytes} bytes, got {actual_bytes}"
        )


class StorageQuotaError(StorageError):
    """单池配额不足或写入背压（不应导致推理请求被丢弃）。"""


class StorageUnavailableError(StorageError):
    """存储池或 Master 不可用（超时、断连、服务宕机等）。"""


# ---------------------------------------------------------------------------
# 池配置与抽象存储接口（与既有骨架向后兼容）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MooncakePoolConfig:
    """单副本、无 HA 的 DRAM PoC；每个 Store Service 默认挂载 1 GiB。

    segment_bytes 配置 Store Service 侧挂载容量；global_segment_size 配置本端
    client 向池贡献的本地段字节数，默认 0（纯 client），允许任意非负整数 ``>= 0``。
    metadata_server 只配置发现机制，不选择数据面协议。
    """

    master_address: str
    segment_bytes: int = 1024**3
    metadata_server: str = "P2PHANDSHAKE"
    global_segment_size: int = 0

    def __post_init__(self) -> None:
        _validate_non_empty_trimmed("master_address", self.master_address)
        _validate_non_empty_trimmed("metadata_server", self.metadata_server)
        _validate_positive_int("segment_bytes", self.segment_bytes)
        _validate_non_negative_int("global_segment_size", self.global_segment_size)


@dataclass(frozen=True)
class DeepInferConfig:
    """block、SWA 各用一套 Mooncake Store；服务端口也须在部署时隔离。"""

    block: MooncakePoolConfig
    swa: MooncakePoolConfig

    def __post_init__(self) -> None:
        if self.block.master_address == self.swa.master_address:
            raise ValueError("block and SWA must use different master addresses")


class StorageBackend(ABC):
    """不透明对象接口；key 由引擎生成，buffer 为连续的 host bytes。

    实现必须在调用返回（含抛错）前停止访问调用方 buffer；若 native I/O
    超时后仍在途，须先 drain 或隔离到实现自己持有的 buffer。
    """

    @abstractmethod
    def put(self, key: str, source: memoryview) -> None:
        """发布一个完整对象；写失败抛异常。"""
        raise NotImplementedError

    @abstractmethod
    def get_into(self, key: str, target: memoryview) -> bool:
        """仅完整写入为 True，明确 miss 为 False，其余抛错。非 True 不可消费。"""
        raise NotImplementedError

    @abstractmethod
    def exists(self, key: str) -> bool:
        """检查瞬时存在性；查询失败抛异常，不保证后续读取成功。"""
        raise NotImplementedError


class MooncakeDramStore(StorageBackend):
    """单池占位实现，不建立连接，不返回假 miss。"""

    def __init__(self, config: MooncakePoolConfig) -> None:
        self.config = config

    def put(self, key: str, source: memoryview) -> None:
        raise NotImplementedError("Mooncake DRAM put is not connected")

    def get_into(self, key: str, target: memoryview) -> bool:
        raise NotImplementedError("Mooncake DRAM get_into is not connected")

    def exists(self, key: str) -> bool:
        raise NotImplementedError("Mooncake DRAM exists is not connected")


# ---------------------------------------------------------------------------
# Key 命名空间、layout-id、链式前缀哈希与 SWA 对齐
# ---------------------------------------------------------------------------


def compute_layout_id(
    *,
    layout_version: str,
    dtype: str,
    quantization: str = "none",
    page_size: int = PAGE_SIZE,
    swa_window: int = PAGE_SIZE,
    padding: str = "none",
    layer_group: str = "default",
    parallel_sharding: str = "default",
    extra: Mapping[str, str] | None = None,
) -> str:
    """根据布局、dtype/量化、padding、层分组与并行切分生成确定性 layout-id。"""
    _validate_non_empty_trimmed("layout_version", layout_version)
    _validate_non_empty_trimmed("dtype", dtype)
    _validate_non_empty_trimmed("quantization", quantization)
    _validate_positive_int("page_size", page_size)
    _validate_positive_int("swa_window", swa_window)
    _validate_non_empty_trimmed("padding", padding)
    _validate_non_empty_trimmed("layer_group", layer_group)
    _validate_non_empty_trimmed("parallel_sharding", parallel_sharding)

    h = hashlib.sha256(_LAYOUT_DOMAIN)
    fields_seq: list[tuple[str, str]] = [
        ("layout_version", layout_version),
        ("dtype", dtype),
        ("quantization", quantization),
        ("page_size", str(page_size)),
        ("swa_window", str(swa_window)),
        ("padding", padding),
        ("layer_group", layer_group),
        ("parallel_sharding", parallel_sharding),
    ]
    if extra:
        for k in sorted(extra):
            ks = _validate_non_empty_trimmed("extra key", k)
            vs = _validate_non_empty_trimmed(f"extra[{ks!r}]", extra[k])
            fields_seq.append((f"extra:{ks}", vs))
    for k, v in fields_seq:
        kb = k.encode("utf-8")
        vb = v.encode("utf-8")
        h.update(struct.pack("<II", len(kb), len(vb)))
        h.update(kb)
        h.update(vb)
    return f"{_encode_key_segment(layout_version)}-{h.hexdigest()[:24]}"


@dataclass(frozen=True)
class KeyNamespace:
    """Key 公共前缀上下文。

    逻辑结构：
        ``deepinfer/<schema>/<scope>/<model-revision>/<layout-id>/<kind>/<shard>/<logical-id>``

    同一共享 ``scope`` 内允许不同用户/会话共享前缀；user/session ID 刻意不进入 key。
    ``model_revision``、``adapter_id``、``extra_salt`` 与 ``layout_id`` 严格隔离不同模型修订、
    adapter、额外影响 KV 的输入及不兼容内存布局。
    """

    model_revision: str
    layout_id: str
    scope: str = DEFAULT_SHARED_SCOPE
    schema_version: str = KEY_SCHEMA_VERSION
    adapter_id: str | None = None
    extra_salt: str | None = None

    def __post_init__(self) -> None:
        _validate_non_empty_trimmed("model_revision", self.model_revision)
        _validate_non_empty_trimmed("layout_id", self.layout_id)
        _validate_non_empty_trimmed("scope", self.scope)
        _validate_non_empty_trimmed("schema_version", self.schema_version)
        norm_adapter = _validate_optional_trimmed("adapter_id", self.adapter_id)
        norm_salt = _validate_optional_trimmed("extra_salt", self.extra_salt)
        object.__setattr__(self, "adapter_id", norm_adapter)
        object.__setattr__(self, "extra_salt", norm_salt)

    @property
    def revision_segment(self) -> str:
        base = _encode_key_segment(self.model_revision)
        if self.adapter_id is None and self.extra_salt is None:
            return base
        h = hashlib.sha256(_REVISION_EXTRA_DOMAIN)
        for label, val in (
            ("adapter_id", self.adapter_id or ""),
            ("extra_salt", self.extra_salt or ""),
        ):
            lb = label.encode("utf-8")
            vb = val.encode("utf-8")
            h.update(struct.pack("<II", len(lb), len(vb)))
            h.update(lb)
            h.update(vb)
        return f"{base}~{h.hexdigest()[:16]}"

    @property
    def prefix_path(self) -> str:
        return (
            f"deepinfer/{_encode_key_segment(self.schema_version)}"
            f"/{_encode_key_segment(self.scope)}"
            f"/{self.revision_segment}"
            f"/{_encode_key_segment(self.layout_id)}"
        )


def compute_swa_checkpoint(
    seq_len: int,
    *,
    page_size: int = PAGE_SIZE,
    is_last_chunk: bool = True,
) -> int | None:
    """计算 DeepInfer prefill SWA checkpoint 对齐锚点。

    规则：对最后一个 prefill chunk，在完整序列长度 ``L`` 留出最后一个 token 后按
    ``C = ((L - 1) // page_size) * page_size`` 对齐；``C < page_size`` 或非最后 chunk
    返回 ``None``（不保存）。
    """
    _validate_non_negative_int("seq_len", seq_len)
    _validate_positive_int("page_size", page_size)
    if not is_last_chunk or seq_len <= page_size:
        return None
    anchor = ((seq_len - 1) // page_size) * page_size
    return anchor if anchor >= page_size else None


def hash_block_prefix_chain(
    token_ids: Sequence[int],
    *,
    page_size: int = PAGE_SIZE,
) -> tuple[str, ...]:
    """按 ``page_size`` 计算所有满页的链式 SHA-256 前缀哈希。

    每页哈希同时绑定页位置与该位置之前的全部前缀 token，跨进程确定且不暴露原始 prompt。
    """
    _validate_positive_int("page_size", page_size)
    n_pages = len(token_ids) // page_size
    if n_pages == 0:
        # 仍校验尾部 token 类型，避免非法输入静默跳过。
        for tok in token_ids:
            if isinstance(tok, bool) or not isinstance(tok, int):
                raise TypeError("token_ids must contain integers")
        return ()

    prev = hashlib.sha256(_PREFIX_ROOT_DOMAIN).digest()
    out: list[str] = []
    for page_idx in range(n_pages):
        start = page_idx * page_size
        page_tokens = token_ids[start : start + page_size]
        buf = bytearray(page_size * 8)
        for i, tok in enumerate(page_tokens):
            if isinstance(tok, bool) or not isinstance(tok, int):
                raise TypeError("token_ids must contain integers")
            struct.pack_into("<q", buf, i * 8, tok)
        h = hashlib.sha256()
        h.update(_BLOCK_PAGE_DOMAIN)
        h.update(prev)
        h.update(struct.pack("<QQ", page_idx, page_size))
        h.update(buf)
        prev = h.digest()
        out.append(prev.hex())
    return tuple(out)


def encode_block_key(
    namespace: KeyNamespace,
    *,
    page_idx: int,
    prefix_hash: str,
    shard: str,
) -> str:
    """编码单个 block KV 页分片的对象 key。"""
    _validate_non_negative_int("page_idx", page_idx)
    _validate_non_empty_trimmed("prefix_hash", prefix_hash)
    _validate_non_empty_trimmed("shard", shard)
    logical_id = f"p{page_idx}-{_encode_key_segment(prefix_hash)}"
    return f"{namespace.prefix_path}/{KIND_BLOCK}/{_encode_key_segment(shard)}/{logical_id}"


def encode_swa_key(
    namespace: KeyNamespace,
    *,
    anchor: int,
    prefix_hash: str,
    window_size: int,
    valid_len: int,
    shard: str,
) -> str:
    """编码单个 SWA checkpoint 分片的对象 key。

    绑定：完整前缀哈希（非仅最后 W 个 token）、绝对对齐锚点 ``anchor``、窗口大小 ``window_size``
    及有效范围长度 ``valid_len``。
    """
    _validate_positive_int("anchor", anchor)
    _validate_non_empty_trimmed("prefix_hash", prefix_hash)
    _validate_positive_int("window_size", window_size)
    _validate_positive_int("valid_len", valid_len)
    if valid_len > window_size or valid_len > anchor:
        raise ValueError(
            f"valid_len ({valid_len}) must not exceed min(anchor={anchor}, window_size={window_size})"
        )
    _validate_non_empty_trimmed("shard", shard)

    h = hashlib.sha256()
    h.update(_SWA_CHECKPOINT_DOMAIN)
    h.update(prefix_hash.encode("utf-8"))
    h.update(struct.pack("<QQQ", anchor, window_size, valid_len))
    logical_id = f"a{anchor}-w{window_size}-v{valid_len}-{h.hexdigest()[:32]}"
    return f"{namespace.prefix_path}/{KIND_SWA}/{_encode_key_segment(shard)}/{logical_id}"


def block_keys_for_tokens(
    namespace: KeyNamespace,
    token_ids: Sequence[int],
    *,
    shards: Sequence[str],
    page_size: int = PAGE_SIZE,
) -> tuple[dict[str, str], ...]:
    """为 ``token_ids`` 的每个完整 block 页生成 ``{shard: key}`` 映射元组。"""
    if not shards:
        raise ValueError("shards must be non-empty")
    norm_shards = tuple(_validate_non_empty_trimmed("shard", s) for s in shards)
    hashes = hash_block_prefix_chain(token_ids, page_size=page_size)
    return tuple(
        {
            shard: encode_block_key(
                namespace,
                page_idx=page_idx,
                prefix_hash=prefix_hash,
                shard=shard,
            )
            for shard in norm_shards
        }
        for page_idx, prefix_hash in enumerate(hashes)
    )


def swa_keys_for_tokens(
    namespace: KeyNamespace,
    token_ids: Sequence[int],
    *,
    shards: Sequence[str],
    anchor: int | None = None,
    page_size: int = PAGE_SIZE,
    swa_window: int = PAGE_SIZE,
    valid_len: int | None = None,
    is_last_chunk: bool = True,
) -> tuple[int | None, dict[str, str]]:
    """为 ``token_ids`` 在对齐锚点生成 SWA checkpoint ``(anchor, {shard: key})``。

    ``anchor is None`` 时走 prefill 对齐规则 ``compute_swa_checkpoint``；
    显式传入 ``anchor`` 时校验其为 ``page_size`` 的正整数倍且不超过 ``len(token_ids)``
    （对应 decode 结束时的最新已完成副本锚点）。
    """
    if not shards:
        raise ValueError("shards must be non-empty")
    norm_shards = tuple(_validate_non_empty_trimmed("shard", s) for s in shards)
    _validate_positive_int("page_size", page_size)
    _validate_positive_int("swa_window", swa_window)

    if anchor is None:
        resolved_anchor = compute_swa_checkpoint(
            len(token_ids), page_size=page_size, is_last_chunk=is_last_chunk
        )
        if resolved_anchor is None:
            return None, {}
    else:
        resolved_anchor = _validate_positive_int("anchor", anchor)
        if resolved_anchor % page_size != 0:
            raise ValueError(
                f"anchor ({resolved_anchor}) must be a multiple of page_size ({page_size})"
            )
        if resolved_anchor > len(token_ids):
            raise ValueError(
                f"anchor ({resolved_anchor}) exceeds token_ids length ({len(token_ids)})"
            )
        if not is_last_chunk:
            return None, {}

    hashes = hash_block_prefix_chain(token_ids[:resolved_anchor], page_size=page_size)
    prefix_hash = hashes[resolved_anchor // page_size - 1]
    resolved_valid = (
        min(resolved_anchor, swa_window)
        if valid_len is None
        else _validate_positive_int("valid_len", valid_len)
    )
    keys = {
        shard: encode_swa_key(
            namespace,
            anchor=resolved_anchor,
            prefix_hash=prefix_hash,
            window_size=swa_window,
            valid_len=resolved_valid,
            shard=shard,
        )
        for shard in norm_shards
    }
    return resolved_anchor, keys


# ---------------------------------------------------------------------------
# 内存 FakeStorageBackend（LRU 字节配额淘汰 + 故障注入 + 线程安全）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FakeBackendStats:
    used_bytes: int
    capacity_bytes: int | None
    object_count: int
    put_count: int
    get_hits: int
    get_misses: int
    exists_count: int
    eviction_count: int
    evicted_bytes: int


@dataclass
class _FaultRule:
    op: str
    error: Exception | FaultHook
    key: str | None = None
    key_prefix: str | None = None
    remaining: int | None = None


class FakeStorageBackend(StorageBackend):
    """线程安全的内存字节存储后端，支持字节配额 LRU 淘汰与细粒度故障注入。

    供 Phase 1A 离线单测与 Phase 1C 引擎薄适配集成测试复用。
    """

    _VALID_OPS = frozenset({"put", "get_into", "exists", "all", "*"})

    def __init__(
        self,
        capacity_bytes: int | None = None,
        *,
        name: str = "fake",
        exists_touches_lru: bool = True,
    ) -> None:
        if capacity_bytes is not None:
            _validate_positive_int("capacity_bytes", capacity_bytes)
        _validate_non_empty_trimmed("name", name)
        self.name = name
        self._capacity_bytes = capacity_bytes
        self._exists_touches_lru = bool(exists_touches_lru)
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, bytes] = OrderedDict()
        self._used_bytes = 0
        self._put_count = 0
        self._get_hits = 0
        self._get_misses = 0
        self._exists_count = 0
        self._eviction_count = 0
        self._evicted_bytes = 0
        self._faults: list[_FaultRule] = []

    @property
    def capacity_bytes(self) -> int | None:
        return self._capacity_bytes

    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used_bytes

    @property
    def object_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def eviction_count(self) -> int:
        with self._lock:
            return self._eviction_count

    def stats(self) -> FakeBackendStats:
        with self._lock:
            return FakeBackendStats(
                used_bytes=self._used_bytes,
                capacity_bytes=self._capacity_bytes,
                object_count=len(self._entries),
                put_count=self._put_count,
                get_hits=self._get_hits,
                get_misses=self._get_misses,
                exists_count=self._exists_count,
                eviction_count=self._eviction_count,
                evicted_bytes=self._evicted_bytes,
            )

    def keys(self) -> tuple[str, ...]:
        """返回当前驻留 key 的快照（按 LRU → MRU 顺序）。"""
        with self._lock:
            return tuple(self._entries.keys())

    def delete(self, key: str) -> bool:
        """删除单个对象，用于模拟单对象淘汰或部分分片丢失。"""
        with self._lock:
            old = self._entries.pop(key, None)
            if old is None:
                return False
            self._used_bytes -= len(old)
            return True

    def clear(self) -> None:
        """清空池内全部对象，模拟节点重启或缓存变冷。"""
        with self._lock:
            self._entries.clear()
            self._used_bytes = 0

    def inject_fault(
        self,
        op: str,
        error: Exception | type[Exception] | FaultHook,
        *,
        key: str | None = None,
        key_prefix: str | None = None,
        remaining: int | None = None,
    ) -> None:
        """注入指定操作的故障（支持按 key / 前缀过滤及次数限制）。"""
        if op not in self._VALID_OPS:
            raise ValueError(f"unsupported op {op!r}; expected one of {sorted(self._VALID_OPS)}")
        if remaining is not None:
            _validate_positive_int("remaining", remaining)
        if isinstance(error, type) and issubclass(error, Exception):
            resolved: Exception | FaultHook = error(f"injected fault on {self.name}.{op}")
        elif isinstance(error, Exception) or callable(error):
            resolved = error
        else:
            raise TypeError("error must be an Exception instance/class or callable")
        with self._lock:
            self._faults.append(
                _FaultRule(
                    op=op,
                    error=resolved,
                    key=key,
                    key_prefix=key_prefix,
                    remaining=remaining,
                )
            )

    def clear_faults(self) -> None:
        with self._lock:
            self._faults.clear()

    def set_unavailable(self, error: Exception | None = None) -> None:
        """快捷方法：让本池所有操作持续报错，模拟 Master/Store 宕机。"""
        err = error if error is not None else StorageUnavailableError(f"pool {self.name!r} unavailable")
        with self._lock:
            self._faults.clear()
            self._faults.append(_FaultRule(op="all", error=err, remaining=None))

    def set_available(self) -> None:
        self.clear_faults()

    def _maybe_raise_fault(self, op: str, key: str) -> None:
        exc_to_raise: Exception | None = None
        hook_to_call: FaultHook | None = None
        with self._lock:
            for idx, rule in enumerate(self._faults):
                if rule.op not in (op, "all", "*"):
                    continue
                if rule.key is not None and rule.key != key:
                    continue
                if rule.key_prefix is not None and not key.startswith(rule.key_prefix):
                    continue
                if rule.remaining is not None:
                    rule.remaining -= 1
                    if rule.remaining <= 0:
                        self._faults.pop(idx)
                if isinstance(rule.error, Exception):
                    exc_to_raise = rule.error
                else:
                    hook_to_call = rule.error
                break
        if hook_to_call is not None:
            # 回调在锁外执行，允许测试在 hook 内调用 delete/clear 模拟 TOCTOU 竞态而不死锁。
            exc_to_raise = hook_to_call(key)
        if exc_to_raise is not None:
            raise exc_to_raise

    def put(self, key: str, source: memoryview) -> None:
        _validate_non_empty_trimmed("key", key)
        view = _as_contiguous_bytes_view(source, writable=False)
        self._maybe_raise_fault("put", key)
        # 在拷贝后立即脱离对调用方 buffer 的引用，满足返回后不再访问的契约。
        payload = view.tobytes()
        size = len(payload)

        with self._lock:
            if self._capacity_bytes is not None and size > self._capacity_bytes:
                raise StorageQuotaError(
                    f"object {key!r} ({size} bytes) exceeds pool {self.name!r} "
                    f"capacity ({self._capacity_bytes} bytes)"
                )
            old = self._entries.pop(key, None)
            if old is not None:
                self._used_bytes -= len(old)

            if self._capacity_bytes is not None:
                while self._entries and self._used_bytes + size > self._capacity_bytes:
                    _, evicted = self._entries.popitem(last=False)
                    evicted_len = len(evicted)
                    self._used_bytes -= evicted_len
                    self._eviction_count += 1
                    self._evicted_bytes += evicted_len

            self._entries[key] = payload
            self._used_bytes += size
            self._put_count += 1

    def get_into(self, key: str, target: memoryview) -> bool:
        _validate_non_empty_trimmed("key", key)
        view = _as_contiguous_bytes_view(target, writable=True)
        self._maybe_raise_fault("get_into", key)

        with self._lock:
            payload = self._entries.get(key)
            if payload is None:
                self._get_misses += 1
                return False
            if len(payload) != len(view):
                raise StorageSizeMismatchError(key, expected_bytes=len(view), actual_bytes=len(payload))
            view[:] = payload
            self._entries.move_to_end(key)
            self._get_hits += 1
            return True

    def exists(self, key: str) -> bool:
        _validate_non_empty_trimmed("key", key)
        self._maybe_raise_fault("exists", key)

        with self._lock:
            self._exists_count += 1
            present = key in self._entries
            if present and self._exists_touches_lru:
                self._entries.move_to_end(key)
            return present


# ---------------------------------------------------------------------------
# 双池状态机：恢复计划、写回结果、指标与编排器
# ---------------------------------------------------------------------------


class RecoveryMode(str, Enum):
    """读侧恢复决策模式。"""

    FULL_HIT = "full_hit"
    BOUNDED_REPLAY = "bounded_replay"
    FULL_RECOMPUTE = "full_recompute"


@dataclass(frozen=True)
class RecoveryPlan:
    """单次读侧恢复结果与计算起点计划。

    不变量：
    - ``FULL_HIT``：``hit_tokens > 0``、``swa_hit is True``、``compute_start == hit_tokens``、
      ``replay_tokens == 0``、``overwrite_hit_blocks is False``。
    - ``BOUNDED_REPLAY``：``hit_tokens >= page_size``、``swa_hit is False``、
      ``replay_start == hit_tokens - page_size``、``replay_end == hit_tokens``、
      ``replay_tokens == page_size``、``compute_start == replay_start``、
      ``overwrite_hit_blocks is False``（明确不覆写 ``[0, hit_tokens)`` 已命中 block KV）。
    - ``FULL_RECOMPUTE``：``hit_tokens == 0``、``swa_hit is False``、``compute_start == 0``、
      ``replay_tokens == 0``、``block_payloads`` 与 ``swa_payloads`` 均为空。
    """

    mode: RecoveryMode
    seq_len: int
    hit_tokens: int
    hit_pages: int
    swa_hit: bool
    swa_checkpoint_anchor: int | None
    compute_start: int
    replay_start: int
    replay_end: int
    replay_tokens: int
    unhit_start: int
    unhit_tokens: int
    overwrite_hit_blocks: bool
    preserved_block_tokens: int
    block_payloads: Mapping[int, Mapping[str, memoryview]]
    swa_payloads: Mapping[str, memoryview]
    degraded: bool = False
    degraded_pool: str | None = None
    degraded_error: str | None = None


@dataclass(frozen=True)
class ProbeResult:
    """基于 ``exists`` 的瞬时观测结果（非原子快照，仅供只读探测）。"""

    mode: RecoveryMode
    seq_len: int
    hit_tokens: int
    hit_pages: int
    swa_hit: bool
    swa_checkpoint_anchor: int | None
    compute_start: int
    replay_start: int
    replay_end: int
    replay_tokens: int
    unhit_start: int
    unhit_tokens: int
    overwrite_hit_blocks: bool
    degraded: bool = False
    degraded_pool: str | None = None
    degraded_error: str | None = None


@dataclass(frozen=True)
class SaveResult:
    """单次写回结果；存储失败只记录并降级，不中断推理。"""

    seq_len: int
    block_pages_attempted: int
    block_objects_written: int
    block_errors: tuple[tuple[str, str], ...]
    swa_checkpoint_anchor: int | None
    swa_skipped_reason: str | None
    swa_objects_written: int
    swa_errors: tuple[tuple[str, str], ...]
    backpressure: bool = False

    @property
    def ok(self) -> bool:
        return not self.block_errors and not self.swa_errors

    @property
    def degraded(self) -> bool:
        return bool(self.block_errors or self.swa_errors)


@dataclass(frozen=True)
class DualPoolMetricsSnapshot:
    load_calls: int
    full_hits: int
    bounded_replays: int
    full_recomputes: int
    degraded_reads: int
    block_pages_hit: int
    block_read_errors: int
    swa_read_errors: int
    save_calls: int
    block_objects_written: int
    swa_objects_written: int
    block_write_errors: int
    swa_write_errors: int
    write_backpressure_events: int


def _validate_shard_sizes(name: str, shard_sizes: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    if not shard_sizes:
        raise ValueError(f"{name} must be non-empty")
    out: list[tuple[str, int]] = []
    for shard, size in shard_sizes.items():
        s = _validate_non_empty_trimmed(f"{name} shard", shard)
        n = _validate_positive_int(f"{name}[{s!r}]", size)
        out.append((s, n))
    return tuple(out)


def _default_buffer_factory(_index_or_anchor: int, _shard: str, size: int) -> bytearray:
    return bytearray(size)


class DualPoolStore:
    """DeepInfer 双池（block KV + SWA KV）核心状态机与存储编排器。

    - ``block_store`` 与 ``swa_store`` 必须为独立后端实例，隔离容量与淘汰。
    - 读侧并发发起 block KV 前缀读取/探测与候选 SWA checkpoint 拉取/探测（不等待 block
      搬运完再启动 SWA），最后经严格正确性门禁裁决：
      - block 命中有效前缀且 SWA 命中该边界对应 checkpoint → ``FULL_HIT``；
      - 仅 block 命中而 SWA miss → ``BOUNDED_REPLAY``（回放最后 ``page_size`` 个命中 token +
        未命中后缀，``overwrite_hit_blocks=False`` 保护已命中 block KV 不被覆写）；
      - block 未命中（即使并发预取命中了 SWA） → 必须丢弃 SWA，返回 ``FULL_RECOMPUTE``（绝不单独复用 SWA）；
      - 任一池异常 → 记录错误指标并优雅降级为 ``FULL_RECOMPUTE``，不抛未捕获异常。
    - 写侧按 ``page_size`` 写 block 页，按 ``C = ((L - 1) // page_size) * page_size``
      （或 decode 完成副本的显式对齐锚点）写 SWA；写入失败只记录并降级，不影响推理。
    """

    def __init__(
        self,
        *,
        block_store: StorageBackend,
        swa_store: StorageBackend,
        namespace: KeyNamespace,
        page_size: int = PAGE_SIZE,
        swa_window: int = PAGE_SIZE,
        executor: Executor | None = None,
    ) -> None:
        if block_store is swa_store:
            raise ValueError("block_store and swa_store must be distinct backend instances")
        _validate_positive_int("page_size", page_size)
        _validate_positive_int("swa_window", swa_window)
        if executor is not None and not isinstance(executor, Executor):
            raise TypeError("executor must be None or a concurrent.futures.Executor instance")
        self._block_store = block_store
        self._swa_store = swa_store
        self._namespace = namespace
        self._page_size = page_size
        self._swa_window = swa_window
        self._executor = executor

        self._metrics_lock = threading.Lock()
        self._load_calls = 0
        self._full_hits = 0
        self._bounded_replays = 0
        self._full_recomputes = 0
        self._degraded_reads = 0
        self._block_pages_hit = 0
        self._block_read_errors = 0
        self._swa_read_errors = 0
        self._save_calls = 0
        self._block_objects_written = 0
        self._swa_objects_written = 0
        self._block_write_errors = 0
        self._swa_write_errors = 0
        self._write_backpressure_events = 0

    @property
    def namespace(self) -> KeyNamespace:
        return self._namespace

    @property
    def page_size(self) -> int:
        return self._page_size

    @property
    def swa_window(self) -> int:
        return self._swa_window

    @property
    def block_store(self) -> StorageBackend:
        return self._block_store

    @property
    def swa_store(self) -> StorageBackend:
        return self._swa_store

    def metrics_snapshot(self) -> DualPoolMetricsSnapshot:
        with self._metrics_lock:
            return DualPoolMetricsSnapshot(
                load_calls=self._load_calls,
                full_hits=self._full_hits,
                bounded_replays=self._bounded_replays,
                full_recomputes=self._full_recomputes,
                degraded_reads=self._degraded_reads,
                block_pages_hit=self._block_pages_hit,
                block_read_errors=self._block_read_errors,
                swa_read_errors=self._swa_read_errors,
                save_calls=self._save_calls,
                block_objects_written=self._block_objects_written,
                swa_objects_written=self._swa_objects_written,
                block_write_errors=self._block_write_errors,
                swa_write_errors=self._swa_write_errors,
                write_backpressure_events=self._write_backpressure_events,
            )

    def _resolve_max_hit_pages(self, seq_len: int, max_hit_tokens: int | None) -> int:
        if max_hit_tokens is not None:
            _validate_non_negative_int("max_hit_tokens", max_hit_tokens)
        if seq_len <= 1:
            return 0
        # 必须至少保留最后一个 token 供前向产生 logits。
        effective_cap = seq_len - 1
        if max_hit_tokens is not None:
            effective_cap = min(effective_cap, max_hit_tokens)
        return effective_cap // self._page_size

    def _full_recompute_plan(
        self,
        seq_len: int,
        *,
        degraded: bool = False,
        degraded_pool: str | None = None,
        degraded_error: str | None = None,
    ) -> RecoveryPlan:
        return RecoveryPlan(
            mode=RecoveryMode.FULL_RECOMPUTE,
            seq_len=seq_len,
            hit_tokens=0,
            hit_pages=0,
            swa_hit=False,
            swa_checkpoint_anchor=None,
            compute_start=0,
            replay_start=0,
            replay_end=0,
            replay_tokens=0,
            unhit_start=0,
            unhit_tokens=seq_len,
            overwrite_hit_blocks=False,
            preserved_block_tokens=0,
            block_payloads={},
            swa_payloads={},
            degraded=degraded,
            degraded_pool=degraded_pool,
            degraded_error=degraded_error,
        )

    def _run_concurrently(
        self,
        fn_a: Callable[[], _T1],
        fn_b: Callable[[], _T2],
    ) -> tuple[_T1, _T2]:
        """并发执行 block 与 SWA 任务，并在返回或抛错前确保双方线程全部退出。"""
        if self._executor is not None:
            fut_a = self._executor.submit(fn_a)
            fut_b = self._executor.submit(fn_b)
            wait((fut_a, fut_b))
            return fut_a.result(), fut_b.result()

        with ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="deepinfer-dual-read",
        ) as pool:
            fut_a = pool.submit(fn_a)
            fut_b = pool.submit(fn_b)
            wait((fut_a, fut_b))
            return fut_a.result(), fut_b.result()

    def _load_block_prefix(
        self,
        prefix_hashes: Sequence[str],
        norm_block_shards: tuple[tuple[str, int], ...],
        blk_alloc: BufferFactory,
    ) -> tuple[dict[int, dict[str, memoryview]], Exception | None]:
        """读取最长连续且全部必需 shard 均完整的 block 前缀。"""
        block_payloads: dict[int, dict[str, memoryview]] = {}
        for page_idx, prefix_hash in enumerate(prefix_hashes):
            page_shards: dict[str, memoryview] = {}
            page_complete = True
            for shard, expected_size in norm_block_shards:
                key = encode_block_key(
                    self._namespace,
                    page_idx=page_idx,
                    prefix_hash=prefix_hash,
                    shard=shard,
                )
                target_view = _as_contiguous_bytes_view(
                    blk_alloc(page_idx, shard, expected_size), writable=True
                )
                if len(target_view) != expected_size:
                    raise ValueError(
                        f"block_buffer_factory returned {len(target_view)} bytes, "
                        f"expected {expected_size} for page={page_idx} shard={shard!r}"
                    )
                try:
                    found = self._block_store.get_into(key, target_view)
                except Exception as exc:
                    logger.warning(
                        "deepinfer block pool read failed; degrading to full recompute "
                        "(page=%d shard=%s key=%s): %s",
                        page_idx,
                        shard,
                        key,
                        exc,
                    )
                    return {}, exc
                if not found:
                    page_complete = False
                    break
                page_shards[shard] = target_view
            if not page_complete:
                # 丢弃当前不完整页已读到的部分 shard，最长连续前缀在此截断。
                break
            block_payloads[page_idx] = page_shards
        return block_payloads, None

    def _load_swa_checkpoint(
        self,
        anchor: int,
        anchor_prefix_hash: str,
        resolved_window: int,
        resolved_valid: int,
        norm_swa_shards: tuple[tuple[str, int], ...],
        swa_alloc: SwaBufferFactory,
    ) -> tuple[dict[str, memoryview] | None, Exception | None]:
        """读取单个精确对齐锚点的全部 SWA shard；任一 shard miss 返回 (None, None)。"""
        swa_payloads: dict[str, memoryview] = {}
        for shard, expected_size in norm_swa_shards:
            swa_key = encode_swa_key(
                self._namespace,
                anchor=anchor,
                prefix_hash=anchor_prefix_hash,
                window_size=resolved_window,
                valid_len=resolved_valid,
                shard=shard,
            )
            target_view = _as_contiguous_bytes_view(
                swa_alloc(anchor, shard, expected_size), writable=True
            )
            if len(target_view) != expected_size:
                raise ValueError(
                    f"swa_buffer_factory returned {len(target_view)} bytes, "
                    f"expected {expected_size} for anchor={anchor} shard={shard!r}"
                )
            try:
                found = self._swa_store.get_into(swa_key, target_view)
            except Exception as exc:
                logger.warning(
                    "deepinfer SWA pool read failed; degrading to full recompute "
                    "(anchor=%d shard=%s key=%s): %s",
                    anchor,
                    shard,
                    swa_key,
                    exc,
                )
                return None, exc
            if not found:
                return None, None
            swa_payloads[shard] = target_view
        return swa_payloads, None

    def _probe_block_prefix(
        self,
        prefix_hashes: Sequence[str],
        norm_block: tuple[str, ...],
    ) -> tuple[int, Exception | None]:
        hit_pages = 0
        for page_idx, prefix_hash in enumerate(prefix_hashes):
            page_ok = True
            for shard in norm_block:
                key = encode_block_key(
                    self._namespace,
                    page_idx=page_idx,
                    prefix_hash=prefix_hash,
                    shard=shard,
                )
                try:
                    present = self._block_store.exists(key)
                except Exception as exc:
                    logger.warning(
                        "deepinfer block pool probe failed; degrading to full recompute "
                        "(page=%d shard=%s key=%s): %s",
                        page_idx,
                        shard,
                        key,
                        exc,
                    )
                    return 0, exc
                if not present:
                    page_ok = False
                    break
            if not page_ok:
                break
            hit_pages += 1
        return hit_pages, None

    def _probe_swa_checkpoint(
        self,
        anchor: int,
        anchor_prefix_hash: str,
        resolved_window: int,
        resolved_valid: int,
        norm_swa: tuple[str, ...],
    ) -> tuple[bool, Exception | None]:
        for shard in norm_swa:
            swa_key = encode_swa_key(
                self._namespace,
                anchor=anchor,
                prefix_hash=anchor_prefix_hash,
                window_size=resolved_window,
                valid_len=resolved_valid,
                shard=shard,
            )
            try:
                present = self._swa_store.exists(swa_key)
            except Exception as exc:
                logger.warning(
                    "deepinfer SWA pool probe failed; degrading to full recompute "
                    "(anchor=%d shard=%s key=%s): %s",
                    anchor,
                    shard,
                    swa_key,
                    exc,
                )
                return False, exc
            if not present:
                return False, None
        return True, None

    def load(
        self,
        token_ids: Sequence[int],
        *,
        block_shard_sizes: Mapping[str, int],
        swa_shard_sizes: Mapping[str, int],
        max_hit_tokens: int | None = None,
        swa_window: int | None = None,
        swa_valid_len: int | None = None,
        block_buffer_factory: BufferFactory | None = None,
        swa_buffer_factory: SwaBufferFactory | None = None,
    ) -> RecoveryPlan:
        """执行双池并发读取与恢复计划决策。

        并发发起 block KV 前缀加载与候选 SWA checkpoint（上界对齐点）预取，再经最终
        正确性门禁裁决：
        - 仅当 block 命中有效前缀且 SWA 命中该命中边界对应 checkpoint 时返回 ``FULL_HIT``；
        - 若 block 为部分命中（命中边界小于候选锚点），丢弃错位候选 SWA 并补查实际边界 SWA；
        - 若 block 未命中或异常，即使并发预取命中了 SWA 也必须丢弃（禁止单独复用 SWA）；
        - 仅参数校验错误抛异常；任一存储池读写异常均被捕获、计入错误指标并优雅降级为
          ``RecoveryMode.FULL_RECOMPUTE``。
        """
        norm_block_shards = _validate_shard_sizes("block_shard_sizes", block_shard_sizes)
        norm_swa_shards = _validate_shard_sizes("swa_shard_sizes", swa_shard_sizes)
        resolved_window = (
            self._swa_window
            if swa_window is None
            else _validate_positive_int("swa_window", swa_window)
        )
        if swa_valid_len is not None:
            _validate_positive_int("swa_valid_len", swa_valid_len)

        seq_len = len(token_ids)
        max_hit_pages = self._resolve_max_hit_pages(seq_len, max_hit_tokens)
        blk_alloc = block_buffer_factory or _default_buffer_factory
        swa_alloc = swa_buffer_factory or _default_buffer_factory

        # 先计算哈希链（可提前校验 token_ids 合法性）。
        if max_hit_pages == 0:
            hash_block_prefix_chain(token_ids, page_size=self._page_size)
            with self._metrics_lock:
                self._load_calls += 1
                self._full_recomputes += 1
            return self._full_recompute_plan(seq_len)

        candidate_anchor = max_hit_pages * self._page_size
        candidate_valid = (
            min(candidate_anchor, resolved_window) if swa_valid_len is None else swa_valid_len
        )
        if candidate_valid > resolved_window or candidate_valid > candidate_anchor:
            raise ValueError(
                f"swa_valid_len ({candidate_valid}) exceeds "
                f"min(anchor={candidate_anchor}, swa_window={resolved_window})"
            )

        prefix_hashes = hash_block_prefix_chain(
            token_ids[:candidate_anchor],
            page_size=self._page_size,
        )

        # 阶段 1：并发发起 block KV 读取与候选 SWA checkpoint 拉取（不等待 block 搬运完）。
        (block_payloads, block_exc), (cand_swa_payloads, cand_swa_exc) = self._run_concurrently(
            lambda: self._load_block_prefix(prefix_hashes, norm_block_shards, blk_alloc),
            lambda: self._load_swa_checkpoint(
                candidate_anchor,
                prefix_hashes[max_hit_pages - 1],
                resolved_window,
                candidate_valid,
                norm_swa_shards,
                swa_alloc,
            ),
        )

        # 阶段 2：最终正确性门禁裁决。
        if block_exc is not None:
            # block 异常时丢弃任何并发预取到的 SWA 数据。
            with self._metrics_lock:
                self._load_calls += 1
                self._full_recomputes += 1
                self._degraded_reads += 1
                self._block_read_errors += 1
            return self._full_recompute_plan(
                seq_len,
                degraded=True,
                degraded_pool=KIND_BLOCK,
                degraded_error=str(block_exc),
            )

        hit_pages = len(block_payloads)
        if hit_pages == 0:
            # 无可用 block 前缀：即便并发预取命中了 SWA 也必须丢弃，绝不单独复用 SWA。
            if cand_swa_exc is not None:
                with self._metrics_lock:
                    self._load_calls += 1
                    self._full_recomputes += 1
                    self._degraded_reads += 1
                    self._swa_read_errors += 1
                return self._full_recompute_plan(
                    seq_len,
                    degraded=True,
                    degraded_pool=KIND_SWA,
                    degraded_error=str(cand_swa_exc),
                )
            with self._metrics_lock:
                self._load_calls += 1
                self._full_recomputes += 1
            return self._full_recompute_plan(seq_len)

        hit_tokens = hit_pages * self._page_size

        if hit_tokens == candidate_anchor:
            swa_payloads = cand_swa_payloads
            swa_exc = cand_swa_exc
        else:
            # block 部分前缀命中：丢弃与 hit_tokens 不匹配的候选 SWA，查精确命中边界。
            if cand_swa_exc is not None:
                swa_payloads = None
                swa_exc = cand_swa_exc
            else:
                resolved_valid = (
                    min(hit_tokens, resolved_window) if swa_valid_len is None else swa_valid_len
                )
                if resolved_valid > resolved_window or resolved_valid > hit_tokens:
                    raise ValueError(
                        f"swa_valid_len ({resolved_valid}) exceeds "
                        f"min(anchor={hit_tokens}, swa_window={resolved_window})"
                    )
                swa_payloads, swa_exc = self._load_swa_checkpoint(
                    hit_tokens,
                    prefix_hashes[hit_pages - 1],
                    resolved_window,
                    resolved_valid,
                    norm_swa_shards,
                    swa_alloc,
                )

        if swa_exc is not None:
            with self._metrics_lock:
                self._load_calls += 1
                self._full_recomputes += 1
                self._degraded_reads += 1
                self._swa_read_errors += 1
            return self._full_recompute_plan(
                seq_len,
                degraded=True,
                degraded_pool=KIND_SWA,
                degraded_error=str(swa_exc),
            )

        if swa_payloads is not None:
            with self._metrics_lock:
                self._load_calls += 1
                self._full_hits += 1
                self._block_pages_hit += hit_pages
            return RecoveryPlan(
                mode=RecoveryMode.FULL_HIT,
                seq_len=seq_len,
                hit_tokens=hit_tokens,
                hit_pages=hit_pages,
                swa_hit=True,
                swa_checkpoint_anchor=hit_tokens,
                compute_start=hit_tokens,
                replay_start=hit_tokens,
                replay_end=hit_tokens,
                replay_tokens=0,
                unhit_start=hit_tokens,
                unhit_tokens=seq_len - hit_tokens,
                overwrite_hit_blocks=False,
                preserved_block_tokens=hit_tokens,
                block_payloads=block_payloads,
                swa_payloads=swa_payloads,
            )

        # block 命中但 SWA miss（含部分 shard 缺失）：返回有界重放计划，
        # 回放最后 page_size 个命中 token + 未命中后缀，仅重建 SWA，明确不覆写已命中 block KV。
        replay_start = hit_tokens - self._page_size
        with self._metrics_lock:
            self._load_calls += 1
            self._bounded_replays += 1
            self._block_pages_hit += hit_pages
        return RecoveryPlan(
            mode=RecoveryMode.BOUNDED_REPLAY,
            seq_len=seq_len,
            hit_tokens=hit_tokens,
            hit_pages=hit_pages,
            swa_hit=False,
            swa_checkpoint_anchor=None,
            compute_start=replay_start,
            replay_start=replay_start,
            replay_end=hit_tokens,
            replay_tokens=self._page_size,
            unhit_start=hit_tokens,
            unhit_tokens=seq_len - hit_tokens,
            overwrite_hit_blocks=False,
            preserved_block_tokens=hit_tokens,
            block_payloads=block_payloads,
            swa_payloads={},
        )

    def _full_recompute_probe(
        self,
        seq_len: int,
        *,
        degraded: bool = False,
        degraded_pool: str | None = None,
        degraded_error: str | None = None,
    ) -> ProbeResult:
        return ProbeResult(
            mode=RecoveryMode.FULL_RECOMPUTE,
            seq_len=seq_len,
            hit_tokens=0,
            hit_pages=0,
            swa_hit=False,
            swa_checkpoint_anchor=None,
            compute_start=0,
            replay_start=0,
            replay_end=0,
            replay_tokens=0,
            unhit_start=0,
            unhit_tokens=seq_len,
            overwrite_hit_blocks=False,
            degraded=degraded,
            degraded_pool=degraded_pool,
            degraded_error=degraded_error,
        )

    def probe(
        self,
        token_ids: Sequence[int],
        *,
        block_shards: Sequence[str],
        swa_shards: Sequence[str],
        max_hit_tokens: int | None = None,
        swa_window: int | None = None,
        swa_valid_len: int | None = None,
    ) -> ProbeResult:
        """基于 ``exists`` 的并发轻量探测（仅作瞬时观测，权威恢复请使用 ``load``）。"""
        if not block_shards:
            raise ValueError("block_shards must be non-empty")
        if not swa_shards:
            raise ValueError("swa_shards must be non-empty")
        norm_block = tuple(_validate_non_empty_trimmed("block_shard", s) for s in block_shards)
        norm_swa = tuple(_validate_non_empty_trimmed("swa_shard", s) for s in swa_shards)
        resolved_window = (
            self._swa_window
            if swa_window is None
            else _validate_positive_int("swa_window", swa_window)
        )
        if swa_valid_len is not None:
            _validate_positive_int("swa_valid_len", swa_valid_len)

        seq_len = len(token_ids)
        max_hit_pages = self._resolve_max_hit_pages(seq_len, max_hit_tokens)
        if max_hit_pages == 0:
            hash_block_prefix_chain(token_ids, page_size=self._page_size)
            return self._full_recompute_probe(seq_len)

        candidate_anchor = max_hit_pages * self._page_size
        candidate_valid = (
            min(candidate_anchor, resolved_window) if swa_valid_len is None else swa_valid_len
        )
        if candidate_valid > resolved_window or candidate_valid > candidate_anchor:
            raise ValueError(
                f"swa_valid_len ({candidate_valid}) exceeds "
                f"min(anchor={candidate_anchor}, swa_window={resolved_window})"
            )

        prefix_hashes = hash_block_prefix_chain(
            token_ids[:candidate_anchor],
            page_size=self._page_size,
        )

        # 并发探测 block 前缀与候选 SWA checkpoint。
        (hit_pages, block_exc), (cand_swa_ok, cand_swa_exc) = self._run_concurrently(
            lambda: self._probe_block_prefix(prefix_hashes, norm_block),
            lambda: self._probe_swa_checkpoint(
                candidate_anchor,
                prefix_hashes[max_hit_pages - 1],
                resolved_window,
                candidate_valid,
                norm_swa,
            ),
        )

        if block_exc is not None:
            return self._full_recompute_probe(
                seq_len,
                degraded=True,
                degraded_pool=KIND_BLOCK,
                degraded_error=str(block_exc),
            )

        if hit_pages == 0:
            if cand_swa_exc is not None:
                return self._full_recompute_probe(
                    seq_len,
                    degraded=True,
                    degraded_pool=KIND_SWA,
                    degraded_error=str(cand_swa_exc),
                )
            return self._full_recompute_probe(seq_len)

        hit_tokens = hit_pages * self._page_size
        if hit_tokens == candidate_anchor:
            swa_ok = cand_swa_ok
            swa_exc = cand_swa_exc
        else:
            if cand_swa_exc is not None:
                swa_ok = False
                swa_exc = cand_swa_exc
            else:
                resolved_valid = (
                    min(hit_tokens, resolved_window) if swa_valid_len is None else swa_valid_len
                )
                if resolved_valid > resolved_window or resolved_valid > hit_tokens:
                    raise ValueError(
                        f"swa_valid_len ({resolved_valid}) exceeds "
                        f"min(anchor={hit_tokens}, swa_window={resolved_window})"
                    )
                swa_ok, swa_exc = self._probe_swa_checkpoint(
                    hit_tokens,
                    prefix_hashes[hit_pages - 1],
                    resolved_window,
                    resolved_valid,
                    norm_swa,
                )

        if swa_exc is not None:
            return self._full_recompute_probe(
                seq_len,
                degraded=True,
                degraded_pool=KIND_SWA,
                degraded_error=str(swa_exc),
            )

        if swa_ok:
            return ProbeResult(
                mode=RecoveryMode.FULL_HIT,
                seq_len=seq_len,
                hit_tokens=hit_tokens,
                hit_pages=hit_pages,
                swa_hit=True,
                swa_checkpoint_anchor=hit_tokens,
                compute_start=hit_tokens,
                replay_start=hit_tokens,
                replay_end=hit_tokens,
                replay_tokens=0,
                unhit_start=hit_tokens,
                unhit_tokens=seq_len - hit_tokens,
                overwrite_hit_blocks=False,
            )

        replay_start = hit_tokens - self._page_size
        return ProbeResult(
            mode=RecoveryMode.BOUNDED_REPLAY,
            seq_len=seq_len,
            hit_tokens=hit_tokens,
            hit_pages=hit_pages,
            swa_hit=False,
            swa_checkpoint_anchor=None,
            compute_start=replay_start,
            replay_start=replay_start,
            replay_end=hit_tokens,
            replay_tokens=self._page_size,
            unhit_start=hit_tokens,
            unhit_tokens=seq_len - hit_tokens,
            overwrite_hit_blocks=False,
        )

    def save(
        self,
        token_ids: Sequence[int],
        *,
        block_pages: Mapping[int, Mapping[str, BufferLike]] | None = None,
        swa_shards: Mapping[str, BufferLike] | None = None,
        is_last_chunk: bool = True,
        swa_anchor: int | None = None,
        swa_window: int | None = None,
        swa_valid_len: int | None = None,
        skip_prefix_pages: int = 0,
    ) -> SaveResult:
        """按 128-token 页写 block KV，在对齐锚点写 SWA checkpoint。

        - ``skip_prefix_pages`` 可保护已命中的前缀 block 页不被误覆写（如 bounded replay 后保存）。
        - 任意后端写入异常均捕获、记录日志与指标并返回 ``SaveResult``，不向推理路径抛未捕获异常。
        """
        _validate_non_negative_int("skip_prefix_pages", skip_prefix_pages)
        resolved_window = (
            self._swa_window
            if swa_window is None
            else _validate_positive_int("swa_window", swa_window)
        )
        if swa_valid_len is not None:
            _validate_positive_int("swa_valid_len", swa_valid_len)

        seq_len = len(token_ids)
        prefix_hashes = hash_block_prefix_chain(token_ids, page_size=self._page_size)
        full_pages = len(prefix_hashes)

        # 校验调用方传入的 block_pages 索引与 buffer 形态（参数错误应尽早暴露）。
        normalized_blocks: list[tuple[int, list[tuple[str, memoryview]]]] = []
        if block_pages is not None:
            for page_idx in sorted(block_pages):
                _validate_non_negative_int("page_idx", page_idx)
                if page_idx >= full_pages:
                    raise ValueError(
                        f"block page_idx={page_idx} exceeds full pages ({full_pages}) for seq_len={seq_len}"
                    )
                if page_idx < skip_prefix_pages:
                    continue
                shard_map = block_pages[page_idx]
                shard_views: list[tuple[str, memoryview]] = []
                for shard, buf in shard_map.items():
                    s = _validate_non_empty_trimmed("block shard", shard)
                    shard_views.append((s, _as_contiguous_bytes_view(buf, writable=False)))
                if shard_views:
                    normalized_blocks.append((page_idx, shard_views))

        # 解析并校验 SWA checkpoint 对齐点。
        resolved_anchor: int | None = None
        swa_skipped_reason: str | None = None
        normalized_swa: list[tuple[str, memoryview]] = []

        if swa_anchor is not None:
            _validate_positive_int("swa_anchor", swa_anchor)
            if swa_anchor % self._page_size != 0:
                raise ValueError(
                    f"swa_anchor ({swa_anchor}) must be a multiple of page_size ({self._page_size})"
                )
            if swa_anchor > seq_len:
                raise ValueError(
                    f"swa_anchor ({swa_anchor}) exceeds seq_len ({seq_len})"
                )

        if not is_last_chunk:
            swa_skipped_reason = "not_last_chunk"
        elif swa_shards is None or not swa_shards:
            swa_skipped_reason = "no_swa_payload"
        else:
            candidate_anchor = (
                swa_anchor
                if swa_anchor is not None
                else compute_swa_checkpoint(
                    seq_len, page_size=self._page_size, is_last_chunk=True
                )
            )
            if candidate_anchor is None:
                swa_skipped_reason = "below_alignment_threshold"
            else:
                resolved_anchor = candidate_anchor
                for shard, buf in swa_shards.items():
                    s = _validate_non_empty_trimmed("swa shard", shard)
                    normalized_swa.append((s, _as_contiguous_bytes_view(buf, writable=False)))

        resolved_valid: int | None = None
        if resolved_anchor is not None:
            resolved_valid = (
                min(resolved_anchor, resolved_window)
                if swa_valid_len is None
                else swa_valid_len
            )
            if resolved_valid > resolved_window or resolved_valid > resolved_anchor:
                raise ValueError(
                    f"swa_valid_len ({resolved_valid}) exceeds "
                    f"min(anchor={resolved_anchor}, swa_window={resolved_window})"
                )

        # 阶段 1：写入 block KV（失败仅记录并降级）。
        block_written = 0
        block_errors: list[tuple[str, str]] = []
        backpressure = False
        backpressure_count = 0

        for page_idx, shard_views in normalized_blocks:
            prefix_hash = prefix_hashes[page_idx]
            for shard, view in shard_views:
                key = encode_block_key(
                    self._namespace,
                    page_idx=page_idx,
                    prefix_hash=prefix_hash,
                    shard=shard,
                )
                try:
                    self._block_store.put(key, view)
                    block_written += 1
                except Exception as exc:
                    if isinstance(exc, StorageQuotaError):
                        backpressure = True
                        backpressure_count += 1
                    logger.warning(
                        "deepinfer block pool write failed; degrading without interrupting inference "
                        "(page=%d shard=%s key=%s): %s",
                        page_idx,
                        shard,
                        key,
                        exc,
                    )
                    block_errors.append((key, str(exc)))

        # 阶段 2：在对齐点写入 SWA checkpoint（失败仅记录并降级）。
        swa_written = 0
        swa_errors: list[tuple[str, str]] = []

        if resolved_anchor is not None and resolved_valid is not None:
            anchor_prefix_hash = prefix_hashes[resolved_anchor // self._page_size - 1]
            for shard, view in normalized_swa:
                key = encode_swa_key(
                    self._namespace,
                    anchor=resolved_anchor,
                    prefix_hash=anchor_prefix_hash,
                    window_size=resolved_window,
                    valid_len=resolved_valid,
                    shard=shard,
                )
                try:
                    self._swa_store.put(key, view)
                    swa_written += 1
                except Exception as exc:
                    if isinstance(exc, StorageQuotaError):
                        backpressure = True
                        backpressure_count += 1
                    logger.warning(
                        "deepinfer SWA pool write failed; degrading without interrupting inference "
                        "(anchor=%d shard=%s key=%s): %s",
                        resolved_anchor,
                        shard,
                        key,
                        exc,
                    )
                    swa_errors.append((key, str(exc)))

        with self._metrics_lock:
            self._save_calls += 1
            self._block_objects_written += block_written
            self._swa_objects_written += swa_written
            self._block_write_errors += len(block_errors)
            self._swa_write_errors += len(swa_errors)
            self._write_backpressure_events += backpressure_count

        return SaveResult(
            seq_len=seq_len,
            block_pages_attempted=len(normalized_blocks),
            block_objects_written=block_written,
            block_errors=tuple(block_errors),
            swa_checkpoint_anchor=resolved_anchor,
            swa_skipped_reason=swa_skipped_reason,
            swa_objects_written=swa_written,
            swa_errors=tuple(swa_errors),
            backpressure=backpressure,
        )
