"""DeepInfer `serve.py` 零侵入双池 Mooncake 适配钩子。

在不修改 DeepInfer 官方源码（`prefix_cache_worker_hook.py`）的前提下，通过
`sys.meta_path` 导入钩子拦截 `prefix_cache_worker_hook._get_mooncake_client(worker)`，
返回鸭子类型兼容的 `DualPoolMooncakeProxy`，将：
- `key.endswith(".st")` 路由到 SWA Mooncake 池（默认 `:50251`）；
- 其余对象（如 `.kv`）路由到 Block Mooncake 池（默认 `:50151`）。

配合同目录下的 `hook_shim/sitecustomize.py`（前置加入 `PYTHONPATH` 并设置
`KVSTORE_DUAL_POOL=1`），可在主进程及 `multiprocessing`（`spawn`/`fork`）
全部 worker 子进程中自动生效。

设计约束：
- 顶层仅使用 Python 标准库（不导入 `mooncake`、`torch`、`torch_npu`）。
- 并发批量调用（`batch_put_from` / `batch_get_into` / `batch_is_exist` / `put_batch`）
  在返回或抛错前必等待两池 future 全部结束，保证调用方 raw memory ptrs 安全。
- 复用 `kvcm.backends.mooncake.client` 的 `_ensure_npu_acl_context` 与
  `load_ascend_local_comm_res`，兼容 A5 NPU 版 Mooncake 的 ACL context 与
  `ASCEND_LOCAL_COMM_RES` 要求。
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import inspect
import logging
import os
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BLOCK_MASTER = "127.0.0.1:50151"
DEFAULT_BLOCK_META = "http://127.0.0.1:8081/metadata"
DEFAULT_SWA_MASTER = "127.0.0.1:50251"
DEFAULT_SWA_META = "http://127.0.0.1:8082/metadata"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PROTOCOL = "tcp"
DEFAULT_LOCAL_BUF = 128 << 20

_MISS_ERROR_CODES = frozenset({-704, -710, -712})
_WORKER_INIT_LOCK = threading.Lock()
_HOOK_INSTALL_LOCK = threading.Lock()
_INSTALLED_FINDER: _DualPoolHookFinder | None = None


def is_swa_key(key: str) -> bool:
    """判定对象键是否归属 SWA 池（`.st` 结尾 → SWA，其余如 `.kv` → Block）。"""
    return isinstance(key, str) and key.endswith(".st")


def _payload_nbytes(payload: Any) -> int:
    if isinstance(payload, (bytes, bytearray)):
        return len(payload)
    if isinstance(payload, memoryview):
        return payload.nbytes
    try:
        return len(payload)
    except TypeError:
        return 0


def _normalize_endpoint(val: str) -> str:
    return val.strip().rstrip("/").lower()


def _parse_non_negative_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw, 0)
    except ValueError as exc:
        raise ValueError(f"invalid integer env {name}={raw!r}") from exc
    if val < 0:
        raise ValueError(f"{name} must be >= 0, got {val}")
    return val


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw, 0)
    except ValueError as exc:
        raise ValueError(f"invalid integer env {name}={raw!r}") from exc
    if val <= 0:
        raise ValueError(f"{name} must be > 0, got {val}")
    return val


def _new_pool_counters() -> dict[str, int]:
    return {
        "puts": 0,
        "put_bytes": 0,
        "put_errors": 0,
        "gets": 0,
        "get_hits": 0,
        "get_misses": 0,
        "get_bytes": 0,
        "get_errors": 0,
        "exists_calls": 0,
        "exists_hits": 0,
        "exists_errors": 0,
        "removes": 0,
        "remove_errors": 0,
        "batch_put_calls": 0,
        "batch_get_calls": 0,
        "batch_exists_calls": 0,
    }


class DualPoolMooncakeProxy:
    """将单池 Mooncake 客户端调用透明分流到独立 Block 池与 SWA 池的代理对象。

    鸭子类型兼容 DeepInfer `prefix_cache_worker_hook.py` 的全部单条与零拷贝批量方法：
    `put` / `get` / `put_batch` / `batch_put_from` / `batch_get_into` /
    `batch_is_exist` / `is_exist` / `remove` / `register_buffer` /
    `unregister_buffer` / `close`。
    """

    def __init__(
        self,
        block_client: Any,
        swa_client: Any,
        *,
        max_workers: int = 2,
        block_master: str = "",
        swa_master: str = "",
    ) -> None:
        if block_client is None or swa_client is None:
            raise ValueError("block_client and swa_client must not be None")
        if block_client is swa_client:
            raise ValueError("block_client and swa_client must be distinct store instances")
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")

        self.block_client = block_client
        self.swa_client = swa_client
        self.block_master = block_master
        self.swa_master = swa_master

        self._executor = ThreadPoolExecutor(
            max_workers=max(2, max_workers),
            thread_name_prefix="deepinfer-dual-proxy",
        )
        self._closed = False
        self._stats_lock = threading.Lock()
        self._stats: dict[str, dict[str, int]] = {
            "block": _new_pool_counters(),
            "swa": _new_pool_counters(),
        }

    def __enter__(self) -> DualPoolMooncakeProxy:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _select_pool(self, key: str) -> tuple[str, Any]:
        if is_swa_key(key):
            return "swa", self.swa_client
        return "block", self.block_client

    def _run_both(
        self,
        fn_block: Callable[[], Any],
        fn_swa: Callable[[], Any],
    ) -> tuple[Any, Any]:
        """并发执行 block 与 SWA 任务；返回或抛错前必等待双方线程结束，保护调用方 raw ptrs。"""
        fut_b = self._executor.submit(fn_block)
        fut_s = self._executor.submit(fn_swa)
        wait((fut_b, fut_s))
        return fut_b.result(), fut_s.result()

    def stats(self) -> dict[str, dict[str, int]]:
        """返回线程安全的按池统计快照（`{"block": {...}, "swa": {...}}`）。"""
        with self._stats_lock:
            return {
                "block": dict(self._stats["block"]),
                "swa": dict(self._stats["swa"]),
            }

    # ------------------------------------------------------------------
    # 单对象接口
    # ------------------------------------------------------------------

    def put(self, key: str, payload: Any, *args: Any, **kwargs: Any) -> int:
        pool_name, client = self._select_pool(key)
        nbytes = _payload_nbytes(payload)
        try:
            rc = client.put(key, payload, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["puts"] += 1
                c["put_errors"] += 1
            raise

        is_err = isinstance(rc, int) and not isinstance(rc, bool) and rc != 0
        with self._stats_lock:
            c = self._stats[pool_name]
            c["puts"] += 1
            if is_err:
                c["put_errors"] += 1
            else:
                c["put_bytes"] += nbytes
        return rc

    def get(self, key: str, *args: Any, **kwargs: Any) -> bytes | None:
        pool_name, client = self._select_pool(key)
        try:
            data = client.get(key, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["gets"] += 1
                c["get_errors"] += 1
            raise

        with self._stats_lock:
            c = self._stats[pool_name]
            c["gets"] += 1
            if data is None or len(data) == 0:
                c["get_misses"] += 1
            else:
                c["get_hits"] += 1
                c["get_bytes"] += len(data)
        return data

    def is_exist(self, key: str, *args: Any, **kwargs: Any) -> Any:
        pool_name, client = self._select_pool(key)
        fn = getattr(client, "is_exist", None) or getattr(client, "exists", None)
        if not callable(fn):
            raise AttributeError(f"{type(client).__name__} provides neither is_exist() nor exists()")
        try:
            rc = fn(key, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["exists_calls"] += 1
                c["exists_errors"] += 1
            raise

        with self._stats_lock:
            c = self._stats[pool_name]
            c["exists_calls"] += 1
            if rc is True or rc == 1:
                c["exists_hits"] += 1
            elif rc is not False and rc != 0:
                c["exists_errors"] += 1
        return rc

    def remove(self, key: str, *args: Any, **kwargs: Any) -> Any:
        pool_name, client = self._select_pool(key)
        fn = getattr(client, "remove", None) or getattr(client, "delete", None)
        if not callable(fn):
            raise AttributeError(f"{type(client).__name__} provides neither remove() nor delete()")
        try:
            rc = fn(key, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["removes"] += 1
                c["remove_errors"] += 1
            raise

        is_err = isinstance(rc, int) and not isinstance(rc, bool) and rc != 0
        with self._stats_lock:
            c = self._stats[pool_name]
            c["removes"] += 1
            if is_err:
                c["remove_errors"] += 1
        return rc

    # ------------------------------------------------------------------
    # 批量 / 零拷贝接口（分区 + 并发派发 + 原序重组）
    # ------------------------------------------------------------------

    def _dispatch_put_batch_pool(
        self,
        pool_name: str,
        client: Any,
        keys: list[str],
        payloads: list[Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> list[int]:
        put_batch_fn = getattr(client, "put_batch", None)
        try:
            if callable(put_batch_fn):
                raw = put_batch_fn(keys, payloads, *args, **kwargs)
            else:
                raw = [client.put(k, p, *args, **kwargs) for k, p in zip(keys, payloads)]
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["batch_put_calls"] += 1
                c["puts"] += len(keys)
                c["put_errors"] += len(keys)
            raise

        if raw is None:
            rcs = [0] * len(keys)
        elif isinstance(raw, int) and not isinstance(raw, bool):
            rcs = [int(raw)] * len(keys)
        else:
            rcs = [int(x) for x in raw]
            if len(rcs) != len(keys):
                raise RuntimeError(
                    f"[{pool_name}] put_batch returned {len(rcs)} results for {len(keys)} keys"
                )

        ok_bytes = 0
        err_cnt = 0
        for rc, payload in zip(rcs, payloads):
            if rc != 0:
                err_cnt += 1
            else:
                ok_bytes += _payload_nbytes(payload)
        with self._stats_lock:
            c = self._stats[pool_name]
            c["batch_put_calls"] += 1
            c["puts"] += len(keys)
            c["put_bytes"] += ok_bytes
            c["put_errors"] += err_cnt
        return rcs

    def put_batch(
        self,
        keys: Sequence[str],
        payloads: Sequence[Any],
        *args: Any,
        **kwargs: Any,
    ) -> int:
        if len(keys) != len(payloads):
            raise ValueError(
                f"put_batch length mismatch: len(keys)={len(keys)} != len(payloads)={len(payloads)}"
            )
        n = len(keys)
        if n == 0:
            return 0

        blk_idx: list[int] = []
        blk_keys: list[str] = []
        blk_vals: list[Any] = []
        swa_idx: list[int] = []
        swa_keys: list[str] = []
        swa_vals: list[Any] = []

        for i, (k, p) in enumerate(zip(keys, payloads)):
            if is_swa_key(k):
                swa_idx.append(i)
                swa_keys.append(k)
                swa_vals.append(p)
            else:
                blk_idx.append(i)
                blk_keys.append(k)
                blk_vals.append(p)

        out: list[int] = [0] * n
        if blk_idx and swa_idx:
            blk_rcs, swa_rcs = self._run_both(
                lambda: self._dispatch_put_batch_pool(
                    "block", self.block_client, blk_keys, blk_vals, args, kwargs
                ),
                lambda: self._dispatch_put_batch_pool(
                    "swa", self.swa_client, swa_keys, swa_vals, args, kwargs
                ),
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        elif blk_idx:
            blk_rcs = self._dispatch_put_batch_pool(
                "block", self.block_client, blk_keys, blk_vals, args, kwargs
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
        else:
            swa_rcs = self._dispatch_put_batch_pool(
                "swa", self.swa_client, swa_keys, swa_vals, args, kwargs
            )
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc

        for rc in out:
            if rc != 0:
                return int(rc)
        return 0

    def _dispatch_batch_put_from_pool(
        self,
        pool_name: str,
        client: Any,
        names: list[str],
        ptrs: list[int],
        sizes: list[int],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> list[int]:
        try:
            raw = client.batch_put_from(names, ptrs, sizes, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["batch_put_calls"] += 1
                c["puts"] += len(names)
                c["put_errors"] += len(names)
            raise

        rcs = list(raw)
        if len(rcs) != len(names):
            raise RuntimeError(
                f"[{pool_name}] batch_put_from returned {len(rcs)} codes for {len(names)} keys"
            )
        ok_bytes = 0
        err_cnt = 0
        for rc, sz in zip(rcs, sizes):
            if rc == 0:
                ok_bytes += int(sz)
            else:
                err_cnt += 1
        with self._stats_lock:
            c = self._stats[pool_name]
            c["batch_put_calls"] += 1
            c["puts"] += len(names)
            c["put_bytes"] += ok_bytes
            c["put_errors"] += err_cnt
        return rcs

    def batch_put_from(
        self,
        names: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
        *args: Any,
        **kwargs: Any,
    ) -> list[int]:
        if not (len(names) == len(ptrs) == len(sizes)):
            raise ValueError(
                f"batch_put_from length mismatch: names={len(names)}, "
                f"ptrs={len(ptrs)}, sizes={len(sizes)}"
            )
        n = len(names)
        if n == 0:
            return []

        blk_idx: list[int] = []
        blk_names: list[str] = []
        blk_ptrs: list[int] = []
        blk_sizes: list[int] = []
        swa_idx: list[int] = []
        swa_names: list[str] = []
        swa_ptrs: list[int] = []
        swa_sizes: list[int] = []

        for i, (k, ptr, sz) in enumerate(zip(names, ptrs, sizes)):
            if is_swa_key(k):
                swa_idx.append(i)
                swa_names.append(k)
                swa_ptrs.append(ptr)
                swa_sizes.append(sz)
            else:
                blk_idx.append(i)
                blk_names.append(k)
                blk_ptrs.append(ptr)
                blk_sizes.append(sz)

        out: list[int] = [0] * n
        if blk_idx and swa_idx:
            blk_rcs, swa_rcs = self._run_both(
                lambda: self._dispatch_batch_put_from_pool(
                    "block", self.block_client, blk_names, blk_ptrs, blk_sizes, args, kwargs
                ),
                lambda: self._dispatch_batch_put_from_pool(
                    "swa", self.swa_client, swa_names, swa_ptrs, swa_sizes, args, kwargs
                ),
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        elif blk_idx:
            blk_rcs = self._dispatch_batch_put_from_pool(
                "block", self.block_client, blk_names, blk_ptrs, blk_sizes, args, kwargs
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
        else:
            swa_rcs = self._dispatch_batch_put_from_pool(
                "swa", self.swa_client, swa_names, swa_ptrs, swa_sizes, args, kwargs
            )
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        return out

    def _dispatch_batch_get_into_pool(
        self,
        pool_name: str,
        client: Any,
        names: list[str],
        ptrs: list[int],
        sizes: list[int],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> list[int]:
        try:
            raw = client.batch_get_into(names, ptrs, sizes, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["batch_get_calls"] += 1
                c["gets"] += len(names)
                c["get_errors"] += len(names)
            raise

        rcs = list(raw)
        if len(rcs) != len(names):
            raise RuntimeError(
                f"[{pool_name}] batch_get_into returned {len(rcs)} codes for {len(names)} keys"
            )
        hits = 0
        misses = 0
        errs = 0
        read_bytes = 0
        for rc, sz in zip(rcs, sizes):
            if rc > 0:
                hits += 1
                read_bytes += int(rc)
            elif rc == 0:
                hits += 1
                read_bytes += int(sz)
            elif rc in _MISS_ERROR_CODES:
                misses += 1
            else:
                errs += 1
        with self._stats_lock:
            c = self._stats[pool_name]
            c["batch_get_calls"] += 1
            c["gets"] += len(names)
            c["get_hits"] += hits
            c["get_misses"] += misses
            c["get_bytes"] += read_bytes
            c["get_errors"] += errs
        return rcs

    def batch_get_into(
        self,
        names: Sequence[str],
        ptrs: Sequence[int],
        sizes: Sequence[int],
        *args: Any,
        **kwargs: Any,
    ) -> list[int]:
        if not (len(names) == len(ptrs) == len(sizes)):
            raise ValueError(
                f"batch_get_into length mismatch: names={len(names)}, "
                f"ptrs={len(ptrs)}, sizes={len(sizes)}"
            )
        n = len(names)
        if n == 0:
            return []

        blk_idx: list[int] = []
        blk_names: list[str] = []
        blk_ptrs: list[int] = []
        blk_sizes: list[int] = []
        swa_idx: list[int] = []
        swa_names: list[str] = []
        swa_ptrs: list[int] = []
        swa_sizes: list[int] = []

        for i, (k, ptr, sz) in enumerate(zip(names, ptrs, sizes)):
            if is_swa_key(k):
                swa_idx.append(i)
                swa_names.append(k)
                swa_ptrs.append(ptr)
                swa_sizes.append(sz)
            else:
                blk_idx.append(i)
                blk_names.append(k)
                blk_ptrs.append(ptr)
                blk_sizes.append(sz)

        out: list[int] = [0] * n
        if blk_idx and swa_idx:
            blk_rcs, swa_rcs = self._run_both(
                lambda: self._dispatch_batch_get_into_pool(
                    "block", self.block_client, blk_names, blk_ptrs, blk_sizes, args, kwargs
                ),
                lambda: self._dispatch_batch_get_into_pool(
                    "swa", self.swa_client, swa_names, swa_ptrs, swa_sizes, args, kwargs
                ),
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        elif blk_idx:
            blk_rcs = self._dispatch_batch_get_into_pool(
                "block", self.block_client, blk_names, blk_ptrs, blk_sizes, args, kwargs
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
        else:
            swa_rcs = self._dispatch_batch_get_into_pool(
                "swa", self.swa_client, swa_names, swa_ptrs, swa_sizes, args, kwargs
            )
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        return out

    def _dispatch_batch_is_exist_pool(
        self,
        pool_name: str,
        client: Any,
        keys: list[str],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> list[int]:
        try:
            raw = client.batch_is_exist(keys, *args, **kwargs)
        except Exception:
            with self._stats_lock:
                c = self._stats[pool_name]
                c["batch_exists_calls"] += 1
                c["exists_calls"] += len(keys)
                c["exists_errors"] += len(keys)
            raise

        rcs = list(raw)
        if len(rcs) != len(keys):
            raise RuntimeError(
                f"[{pool_name}] batch_is_exist returned {len(rcs)} codes for {len(keys)} keys"
            )
        hits = 0
        errs = 0
        normalized: list[int] = []
        for rc in rcs:
            if rc is True or (isinstance(rc, int) and not isinstance(rc, bool) and rc == 1):
                hits += 1
                normalized.append(1)
            elif rc is False or (isinstance(rc, int) and not isinstance(rc, bool) and rc == 0):
                normalized.append(0)
            else:
                # 负数错误码（如 -704）归零，避免上游 `[bool(h) for h in hits]` 误判为 True
                errs += 1
                normalized.append(0)
        with self._stats_lock:
            c = self._stats[pool_name]
            c["batch_exists_calls"] += 1
            c["exists_calls"] += len(keys)
            c["exists_hits"] += hits
            c["exists_errors"] += errs
        return normalized

    def batch_is_exist(
        self,
        keys: Sequence[str],
        *args: Any,
        **kwargs: Any,
    ) -> list[int]:
        n = len(keys)
        if n == 0:
            return []

        blk_idx: list[int] = []
        blk_keys: list[str] = []
        swa_idx: list[int] = []
        swa_keys: list[str] = []

        for i, k in enumerate(keys):
            if is_swa_key(k):
                swa_idx.append(i)
                swa_keys.append(k)
            else:
                blk_idx.append(i)
                blk_keys.append(k)

        out: list[int] = [0] * n
        if blk_idx and swa_idx:
            blk_rcs, swa_rcs = self._run_both(
                lambda: self._dispatch_batch_is_exist_pool(
                    "block", self.block_client, blk_keys, args, kwargs
                ),
                lambda: self._dispatch_batch_is_exist_pool(
                    "swa", self.swa_client, swa_keys, args, kwargs
                ),
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        elif blk_idx:
            blk_rcs = self._dispatch_batch_is_exist_pool(
                "block", self.block_client, blk_keys, args, kwargs
            )
            for idx, rc in zip(blk_idx, blk_rcs):
                out[idx] = rc
        else:
            swa_rcs = self._dispatch_batch_is_exist_pool(
                "swa", self.swa_client, swa_keys, args, kwargs
            )
            for idx, rc in zip(swa_idx, swa_rcs):
                out[idx] = rc
        return out

    # ------------------------------------------------------------------
    # 零拷贝 buffer 注册透传（需同时向两池 Transfer Engine 注册）
    # ------------------------------------------------------------------

    def register_buffer(self, ptr: int, size: int) -> int:
        rc_b = self.block_client.register_buffer(ptr, size)
        if isinstance(rc_b, int) and rc_b != 0:
            return rc_b
        rc_s = self.swa_client.register_buffer(ptr, size)
        if isinstance(rc_s, int) and rc_s != 0:
            unreg_b = getattr(self.block_client, "unregister_buffer", None)
            if callable(unreg_b):
                try:
                    unreg_b(ptr)
                except Exception:
                    pass
            return rc_s
        return 0

    def unregister_buffer(self, ptr: int) -> int:
        first_err = 0
        for client in (self.block_client, self.swa_client):
            fn = getattr(client, "unregister_buffer", None)
            if callable(fn):
                rc = fn(ptr)
                if isinstance(rc, int) and rc != 0 and first_err == 0:
                    first_err = rc
        return first_err

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._executor.shutdown(wait=True)
        for name, client in (("block", self.block_client), ("swa", self.swa_client)):
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.warning("[%s] dual-pool proxy close warning: %s", name, exc)


# ---------------------------------------------------------------------------
# 环境变量构建与单客户端 setup 辅助
# ---------------------------------------------------------------------------


def _detect_worker_ascend_device(worker: Any) -> int:
    """探测当前 worker 的 NPU 设备号：优先 torch.npu.current_device()，其次 MOONCAKE_DEVICE，默认 0。"""
    try:
        import torch

        npu = getattr(torch, "npu", None)
        if npu is not None:
            is_avail = getattr(npu, "is_available", None)
            if not callable(is_avail) or is_avail():
                cur = getattr(npu, "current_device", None)
                if callable(cur):
                    dev = int(cur())
                    if dev >= 0:
                        return dev
    except Exception:
        pass

    raw = os.environ.get("MOONCAKE_DEVICE", "").strip()
    if raw:
        try:
            dev = int(raw, 0)
            if dev >= 0:
                return dev
        except ValueError:
            pass

    worker_dev = getattr(worker, "device_id", None)
    if isinstance(worker_dev, int) and not isinstance(worker_dev, bool) and worker_dev >= 0:
        return worker_dev
    return 0


def _default_mooncake_store_factory() -> Any:
    from mooncake.store import MooncakeDistributedStore

    return MooncakeDistributedStore()


def _setup_store_client(
    store: Any,
    *,
    pool_name: str,
    local_hostname: str,
    metadata_server: str,
    global_segment_size: int,
    local_buffer_size: int,
    protocol: str,
    device_name: str,
    master_server_address: str,
) -> None:
    """兼容调用 `store.setup(cfg_dict)` 与 7 参数位置版 `store.setup(...)`。"""
    cfg_dict = {
        "local_hostname": local_hostname,
        "metadata_server": metadata_server,
        "global_segment_size": global_segment_size,
        "local_buffer_size": local_buffer_size,
        "protocol": protocol,
        "device_name": device_name,
        "master_server_address": master_server_address,
    }
    positional = (
        local_hostname,
        metadata_server,
        global_segment_size,
        local_buffer_size,
        protocol,
        device_name,
        master_server_address,
    )

    use_dict: bool | None = None
    try:
        sig = inspect.signature(store.setup)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if not has_varargs and len(pos_params) == 1:
            use_dict = True
        elif has_varargs or len(pos_params) >= 7:
            use_dict = False
    except (ValueError, TypeError):
        use_dict = None

    if use_dict is True:
        rc = store.setup(cfg_dict)
    elif use_dict is False:
        rc = store.setup(*positional)
    else:
        try:
            rc = store.setup(*positional)
        except TypeError:
            rc = store.setup(cfg_dict)

    if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
        close_fn = getattr(store, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
        raise RuntimeError(
            f"[{pool_name}] Mooncake store setup failed rc={rc} "
            f"host={local_hostname} master={master_server_address} "
            f"metadata={metadata_server} protocol={protocol}"
        )


def create_dual_pool_proxy_from_env(
    worker: Any,
    *,
    store_factory: Callable[[], Any] | None = None,
) -> DualPoolMooncakeProxy:
    """按环境变量创建并缓存（到 `worker._ext_kv_mc_client`）双池 `DualPoolMooncakeProxy`。"""
    cached = getattr(worker, "_ext_kv_mc_client", None)
    if cached is not None:
        return cached

    with _WORKER_INIT_LOCK:
        cached = getattr(worker, "_ext_kv_mc_client", None)
        if cached is not None:
            return cached

        block_master = os.environ.get("MOONCAKE_BLOCK_MASTER", "").strip() or DEFAULT_BLOCK_MASTER
        block_meta = os.environ.get("MOONCAKE_BLOCK_META", "").strip() or DEFAULT_BLOCK_META
        swa_master = os.environ.get("MOONCAKE_SWA_MASTER", "").strip() or DEFAULT_SWA_MASTER
        swa_meta = os.environ.get("MOONCAKE_SWA_META", "").strip() or DEFAULT_SWA_META

        if _normalize_endpoint(block_master) == _normalize_endpoint(swa_master):
            raise ValueError(
                f"MOONCAKE_BLOCK_MASTER ({block_master!r}) and MOONCAKE_SWA_MASTER "
                f"({swa_master!r}) must be distinct"
            )
        if (
            _normalize_endpoint(block_meta) != "p2phandshake"
            and _normalize_endpoint(block_meta) == _normalize_endpoint(swa_meta)
        ):
            raise ValueError(
                f"MOONCAKE_BLOCK_META ({block_meta!r}) and MOONCAKE_SWA_META "
                f"({swa_meta!r}) must be isolated when not using P2PHANDSHAKE"
            )

        shared_host = os.environ.get("MOONCAKE_HOST", "").strip() or DEFAULT_HOST
        block_host = os.environ.get("MOONCAKE_BLOCK_HOST", "").strip() or shared_host
        swa_host = os.environ.get("MOONCAKE_SWA_HOST", "").strip() or shared_host
        protocol = (os.environ.get("MOONCAKE_PROTOCOL", "").strip() or DEFAULT_PROTOCOL).lower()
        rdma_devices = os.environ.get("MOONCAKE_RDMA_DEVICES", "").strip()

        shared_seg = _parse_non_negative_int_env("MOONCAKE_SEGMENT_BYTES", 0)
        block_seg = _parse_non_negative_int_env("MOONCAKE_BLOCK_SEGMENT_BYTES", shared_seg)
        swa_seg = _parse_non_negative_int_env("MOONCAKE_SWA_SEGMENT_BYTES", shared_seg)
        local_buf = _parse_positive_int_env("MOONCAKE_LOCAL_BUF", DEFAULT_LOCAL_BUF)

        from kvcm.backends.mooncake.client import (
            _ensure_npu_acl_context,
            _preload_openssl_globally,
            load_ascend_local_comm_res,
        )

        device_id = _detect_worker_ascend_device(worker)
        if protocol == "ascend":
            load_ascend_local_comm_res(device_id, overwrite=False)
        _ensure_npu_acl_context(protocol, device_id)
        _preload_openssl_globally()

        factory = store_factory or _default_mooncake_store_factory
        block_store = factory()
        _setup_store_client(
            block_store,
            pool_name="block",
            local_hostname=block_host,
            metadata_server=block_meta,
            global_segment_size=block_seg,
            local_buffer_size=local_buf,
            protocol=protocol,
            device_name=rdma_devices,
            master_server_address=block_master,
        )

        swa_store = factory()
        try:
            _setup_store_client(
                swa_store,
                pool_name="swa",
                local_hostname=swa_host,
                metadata_server=swa_meta,
                global_segment_size=swa_seg,
                local_buffer_size=local_buf,
                protocol=protocol,
                device_name=rdma_devices,
                master_server_address=swa_master,
            )
        except Exception:
            close_fn = getattr(block_store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            raise

        proxy = DualPoolMooncakeProxy(
            block_store,
            swa_store,
            block_master=block_master,
            swa_master=swa_master,
        )
        worker._ext_kv_mc_client = proxy
        logger.info(
            "deepinfer dual-pool Mooncake proxy ready: block=%s (meta=%s seg=%dB) "
            "swa=%s (meta=%s seg=%dB) protocol=%s device=%d",
            block_master,
            block_meta,
            block_seg,
            swa_master,
            swa_meta,
            swa_seg,
            protocol,
            device_id,
        )
        return proxy


# ---------------------------------------------------------------------------
# 零侵入 sys.meta_path 导入拦截钩子
# ---------------------------------------------------------------------------


_DEEPINFER_WORKER_CLASS_LOCATIONS = (
    ("deepinfer.worker.base", "WorkerBase"),
    ("deepinfer.worker.worker", "Worker"),
)


def _is_target_hook_module(fullname: str) -> bool:
    return fullname == "prefix_cache_worker_hook" or fullname.endswith(".prefix_cache_worker_hook")


def _ensure_loaded_worker_classes_ext_kvstore_exists(ext_exists_fn: Any) -> int:
    """对已在 sys.modules 中的 DeepInfer Worker 类补挂 `ext_kvstore_exists`（不主动 import）。"""
    if not callable(ext_exists_fn):
        return 0
    attached = 0
    for mod_name, cls_name in _DEEPINFER_WORKER_CLASS_LOCATIONS:
        wmod = sys.modules.get(mod_name)
        if wmod is None:
            continue
        cls = getattr(wmod, cls_name, None)
        if isinstance(cls, type) and not hasattr(cls, "ext_kvstore_exists"):
            setattr(cls, "ext_kvstore_exists", ext_exists_fn)
            attached += 1
            logger.info("attached missing ext_kvstore_exists on loaded %s.%s", mod_name, cls_name)
    return attached


def _patch_attach_worker_prefix_hooks(module: Any) -> bool:
    """包装 `attach_worker_prefix_hooks(cls)` 补挂上游遗漏的 `ext_kvstore_exists`（幂等）。"""
    ext_exists_fn = getattr(module, "ext_kvstore_exists", None)
    if not callable(ext_exists_fn):
        return False

    wrapped = False
    orig_attach = getattr(module, "attach_worker_prefix_hooks", None)
    if callable(orig_attach) and not getattr(orig_attach, "_dual_pool_ext_exists_wrapped", False):
        module._orig_attach_worker_prefix_hooks = orig_attach

        def _wrapped_attach_worker_prefix_hooks(cls: Any, *args: Any, **kwargs: Any) -> Any:
            result = orig_attach(cls, *args, **kwargs)
            exists_fn = getattr(module, "ext_kvstore_exists", None)
            if callable(exists_fn) and not hasattr(cls, "ext_kvstore_exists"):
                setattr(cls, "ext_kvstore_exists", exists_fn)
            return result

        _wrapped_attach_worker_prefix_hooks._dual_pool_ext_exists_wrapped = True  # type: ignore[attr-defined]
        module.attach_worker_prefix_hooks = _wrapped_attach_worker_prefix_hooks
        wrapped = True
        logger.info(
            "wrapped %s.attach_worker_prefix_hooks to attach ext_kvstore_exists",
            module.__name__,
        )

    attached = _ensure_loaded_worker_classes_ext_kvstore_exists(ext_exists_fn)
    return wrapped or attached > 0


def _patch_hook_module(module: Any) -> bool:
    """将目标模块的 `_get_mooncake_client` 替换为双池代理工厂，并补齐 `ext_kvstore_exists` 挂载（幂等）。"""
    changed = False
    if not getattr(module, "_dual_pool_hook_patched", False):
        orig = getattr(module, "_get_mooncake_client", None)
        if orig is not None:
            module._orig_get_mooncake_client = orig

        def _dual_pool_get_mooncake_client(worker: Any) -> Any:
            if os.environ.get("KVSTORE_DUAL_POOL") == "1":
                return create_dual_pool_proxy_from_env(worker)
            if callable(orig):
                return orig(worker)
            raise RuntimeError(
                "KVSTORE_DUAL_POOL != '1' and prefix_cache_worker_hook had no original _get_mooncake_client"
            )

        module._get_mooncake_client = _dual_pool_get_mooncake_client
        module._dual_pool_hook_patched = True
        changed = True
        logger.info("patched %s._get_mooncake_client with dual-pool Mooncake proxy", module.__name__)

    if _patch_attach_worker_prefix_hooks(module):
        changed = True
    return changed


class _PatchingLoader(importlib.abc.Loader):
    """包装原始 Loader，在 `exec_module` 完成后立即打补丁。"""

    def __init__(self, wrapped: Any) -> None:
        self._wrapped = wrapped

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Any:
        create_fn = getattr(self._wrapped, "create_module", None)
        if callable(create_fn):
            return create_fn(spec)
        return None

    def exec_module(self, module: Any) -> None:
        self._wrapped.exec_module(module)
        _patch_hook_module(module)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class _DualPoolHookFinder(importlib.abc.MetaPathFinder):
    """拦截 `prefix_cache_worker_hook` 导入并自动替换 `_get_mooncake_client`。"""

    def __init__(self) -> None:
        self._local = threading.local()

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if not _is_target_hook_module(fullname):
            return None
        if os.environ.get("KVSTORE_DUAL_POOL") != "1":
            return None

        in_progress: set[str] = getattr(self._local, "in_progress", set())
        if fullname in in_progress:
            return None
        in_progress.add(fullname)
        self._local.in_progress = in_progress
        try:
            for finder in list(sys.meta_path):
                if finder is self:
                    continue
                find_spec_fn = getattr(finder, "find_spec", None)
                if not callable(find_spec_fn):
                    continue
                spec = find_spec_fn(fullname, path, target)
                if spec is not None and spec.loader is not None:
                    spec.loader = _PatchingLoader(spec.loader)
                    return spec
            return None
        finally:
            in_progress.discard(fullname)


def install_dual_pool_hook() -> _DualPoolHookFinder:
    """安装 `sys.meta_path` 导入钩子，并修补已加载的 `prefix_cache_worker_hook` 模块。"""
    global _INSTALLED_FINDER
    with _HOOK_INSTALL_LOCK:
        if _INSTALLED_FINDER is None:
            _INSTALLED_FINDER = _DualPoolHookFinder()
        if _INSTALLED_FINDER not in sys.meta_path:
            sys.meta_path.insert(0, _INSTALLED_FINDER)

        for mod_name, mod in list(sys.modules.items()):
            if mod is not None and _is_target_hook_module(mod_name):
                _patch_hook_module(mod)
        return _INSTALLED_FINDER


def uninstall_dual_pool_hook() -> None:
    """卸载 `sys.meta_path` 导入钩子并还原已修补模块的原 `_get_mooncake_client`（测试收尾用）。"""
    global _INSTALLED_FINDER
    with _HOOK_INSTALL_LOCK:
        if _INSTALLED_FINDER is not None:
            while _INSTALLED_FINDER in sys.meta_path:
                sys.meta_path.remove(_INSTALLED_FINDER)
        for mod_name, mod in list(sys.modules.items()):
            if mod is not None and _is_target_hook_module(mod_name):
                if getattr(mod, "_dual_pool_hook_patched", False):
                    if hasattr(mod, "_orig_get_mooncake_client"):
                        mod._get_mooncake_client = mod._orig_get_mooncake_client
                        delattr(mod, "_orig_get_mooncake_client")
                    if hasattr(mod, "_orig_attach_worker_prefix_hooks"):
                        mod.attach_worker_prefix_hooks = mod._orig_attach_worker_prefix_hooks
                        delattr(mod, "_orig_attach_worker_prefix_hooks")
                    delattr(mod, "_dual_pool_hook_patched")
