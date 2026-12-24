"""vLLM / vllm-ascend 的 key 计算：token 序列 → 块 hash 链 → PoolKey 字符串。

控制面在引擎环境中使用上游实现；独立索引只支持 IndexLayout 指定的固定格式：

- 块 hash 链：vllm ``kv_cache_utils.hash_block_tokens`` +
  ``get_hash_fn_by_name``（仅容器内可用）
- PoolKey 字符串格式：vllm-ascend ``PoolKey.to_string()``
  （rc1 布局 ``.../ascend_store/config_data.py``；main 布局
  ``.../ascend_store/metadata.py``）

容器内按字段名构造上游 ``KeyMetadata``（``dataclasses.fields`` 过滤），
上游格式变化（如 rc1 的 ``pcp_rank`` 字段与 ``@pcp:`` 串在 main 被移除）
自动跟随而不是静默漂移。

容器外（vllm_ascend 不可导入）回退内置 0.30.0 镜像 ``KeySpec`` 并 stderr 警
告；镜像与上游的一致性由漂移哨兵
``tests/test_vllm_keys.py::test_upstream_parity`` 在容器内把关。
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import sys
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields
from functools import cached_property
from typing import Literal

from kvcm.ops.types import IntentInputError

_RANK_RE = re.compile(r"@head_or_tp_rank:(\d+)@")


def parse_key_rank(key: str) -> int:
    """从 PoolKey 字符串提取 head_or_tp_rank。"""
    m = _RANK_RE.search(key)
    if not m:
        raise ValueError(f"key missing @head_or_tp_rank:<n>@: {key!r}")
    return int(m.group(1))


def group_keys_by_rank(keys: list[str]) -> dict[int, list[str]]:
    """按 head_or_tp_rank 分组（组内保持稳定顺序）。"""
    out: dict[int, list[str]] = defaultdict(list)
    for k in keys:
        out[parse_key_rank(k)].append(k)
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# 上游 import（首选路径）
# ---------------------------------------------------------------------------

_UPSTREAM: tuple | Literal[False] | None = None  # (KeyMetadata, PoolKey) | False


def upstream_key_classes() -> tuple | None:
    """lazy-import vllm-ascend (KeyMetadata, PoolKey)；不可导入时返回 None。"""
    global _UPSTREAM
    if _UPSTREAM is not None:
        return _UPSTREAM or None
    try:
        try:  # v0.26 rc1/rc2 布局
            from vllm_ascend.distributed.kv_transfer.kv_pool.ascend_store.config_data import (
                KeyMetadata,
                PoolKey,
            )
        except ImportError:  # main 布局（config_data.py 改名 metadata.py）
            from vllm_ascend.distributed.kv_transfer.kv_pool.ascend_store.metadata import (
                KeyMetadata,
                PoolKey,
            )
        _UPSTREAM = (KeyMetadata, PoolKey)
    except Exception as exc:  # noqa: BLE001 - optional native engine initialization
        if not isinstance(exc, ModuleNotFoundError) or exc.name != "vllm_ascend":
            print(
                f"WARN: cannot load vllm_ascend PoolKey ({exc}); "
                "for multiple platform plugins set VLLM_PLUGINS=ascend before startup",
                file=sys.stderr,
            )
        _UPSTREAM = False
    return _UPSTREAM or None


def _make_keys_upstream(
    model_name: str,
    chunk_hash: str,
    *,
    head_or_tp_rank: int = 0,
    pcp_rank: int = 0,
    dcp_rank: int = 0,
    pp_rank: int = 0,
    kv_cache_group_id: int = 0,
    cache_role: str = "kv",
    cache_family: str = "default",
    num_layers: int = 0,
) -> list[str]:
    """经上游 PoolKey 构造，只传该版本具有的字段（fields 过滤）。"""
    KeyMetadata, PoolKey = upstream_key_classes()  # type: ignore[misc]
    known = {f.name for f in fields(KeyMetadata)}
    wanted = {
        "model_name": model_name,
        "head_or_tp_rank": head_or_tp_rank,
        "pcp_rank": pcp_rank,
        "dcp_rank": dcp_rank,
        "pp_rank": pp_rank,
        "kv_cache_group_id": kv_cache_group_id,
        "cache_role": cache_role,
        "cache_family": cache_family,
    }
    km = KeyMetadata(**{k: v for k, v in wanted.items() if k in known})
    pk = PoolKey(km, chunk_hash)
    if num_layers > 0:
        return [lk.to_string() for lk in pk.split_layers(num_layers)]
    return [pk.to_string()]


# ---------------------------------------------------------------------------
# 离线镜像与独立索引
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeySpec:
    """vLLM-Ascend 0.30.0 格式；旧版显式传 pcp_rank（含 0）。"""

    model_name: str
    chunk_hash: str
    head_or_tp_rank: int = 0
    pcp_rank: int | None = None
    dcp_rank: int = 0
    pp_rank: int = 0
    kv_cache_group_id: int = 0
    cache_role: str = "kv"
    cache_family: str = "default"
    layer_id: int | None = None

    def to_string(self) -> str:
        pcp = "" if self.pcp_rank is None else f"@pcp:{self.pcp_rank}"
        if self.layer_id is None:
            return (
                f"{self.model_name}{pcp}@dcp:{self.dcp_rank}"
                f"@head_or_tp_rank:{self.head_or_tp_rank}"
                f"@pp_rank:{self.pp_rank}"
                f"@group:{self.kv_cache_group_id}"
                f"@cache_role:{self.cache_role}"
                f"@cache_family:{self.cache_family}"
                f"@{self.chunk_hash}"
            )
        return (
            f"{self.model_name}{pcp}@dcp:{self.dcp_rank}"
            f"@head_or_tp_rank:{self.head_or_tp_rank}"
            f"@group:{self.kv_cache_group_id}"
            f"@cache_role:{self.cache_role}"
            f"@cache_family:{self.cache_family}"
            f"@layer_id:{self.layer_id}"
            f"@{self.chunk_hash}"
        )


@dataclass(frozen=True)
class IndexLayout:
    """D8c: one full-attention group, DP/PCP/DCP/PP rank zero."""

    pool_id: str
    model_name: str
    revision: str
    block_size: int
    tp_size: int
    put_step: int = 1
    with_pcp: bool = False
    hash_seed: str = "vllm-none-hash"

    def __post_init__(self) -> None:
        for value in (self.pool_id, self.model_name, self.revision):
            if (
                not isinstance(value, str)
                or not value.strip()
                or value != value.strip()
            ):
                raise ValueError("invalid pool, model or revision")
        if (
            any(c in self.model_name for c in ",@\r\n")
            or type(self.with_pcp) is not bool
        ):
            raise ValueError("invalid object key template")
        if (
            not isinstance(self.hash_seed, str)
            or not self.hash_seed
            or self.hash_seed.strip() != self.hash_seed
        ):
            raise ValueError(
                "hash_seed must be a nonempty string without surrounding whitespace"
            )
        for n in (self.block_size, self.tp_size, self.put_step):
            if type(n) is not int or n <= 0:
                raise ValueError("expected positive integer layout dimensions")
        if self.tp_size % self.put_step:
            raise ValueError("put_step must divide tp_size")

    @property
    def slices(self) -> int:
        return self.tp_size // self.put_step

    @cached_property
    def layout_id(self) -> str:
        profile = asdict(self)
        # Keep the original fingerprint field name for explicitly pinned deployments.
        profile["seed"] = profile.pop("hash_seed")
        profile.update(
            tenant="default",
            template="ascend-full-v1",
            hash="sha256-pickle5",
            extra_keys=None,
        )
        wire = json.dumps(
            profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(wire.encode()).hexdigest()

    def hash_chain(self, tokens: list[int]) -> list[bytes]:
        """vLLM sha256 + hash_block_tokens, pinned protocol 5. Never unpickle input."""
        return list(self.iter_hashes(tokens))

    def iter_hashes(self, tokens: list[int]) -> Iterator[bytes]:
        """Validate untyped inputs (including READY events) before hashing."""
        if not isinstance(tokens, list) or any(
            type(t) is not int or not 0 <= t < 2**31 for t in tokens
        ):
            raise ValueError("invalid token_ids")
        return self.iter_validated_hashes(tokens)

    def iter_validated_hashes(self, tokens: list[int]) -> Iterator[bytes]:
        """Hash full blocks lazily after the caller has checked all token IDs."""
        parent = hashlib.sha256(pickle.dumps(self.hash_seed, protocol=5)).digest()
        b = self.block_size
        blocks = len(tokens) // b
        start, batch_size = 0, 8
        while start < blocks:
            stop = min(blocks, start + batch_size)
            batch = []
            for i in range(start, stop):
                block = (parent, tuple(tokens[i * b : (i + 1) * b]), None)
                parent = hashlib.sha256(pickle.dumps(block, protocol=5)).digest()
                batch.append(parent)
            yield from batch
            start, batch_size = stop, min(512, batch_size * 2)

    @cached_property
    def _prefixes(self) -> tuple[str, ...]:
        return tuple(
            KeySpec(
                self.model_name, "", r, pcp_rank=0 if self.with_pcp else None
            ).to_string()
            for r in range(self.slices)
        )

    def physical_key(self, digest: bytes, slice_idx: int) -> str:
        if type(digest) is not bytes or len(digest) != 32:
            raise ValueError("expected full digest")
        if type(slice_idx) is not int or not 0 <= slice_idx < self.slices:
            raise ValueError("invalid slice")
        return self._prefixes[slice_idx] + digest.hex()

    def parse_object_key(self, key: str) -> tuple[bytes, int]:
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key[-64:]):
            raise ValueError("invalid pool digest")
        digest, rank = bytes.fromhex(key[-64:]), parse_key_rank(key)
        if self.physical_key(digest, rank) != key:
            raise ValueError("foreign or noncanonical object key")
        return digest, rank


_WARNED_MIRROR = False


def expand_store_keys(
    *,
    model_name: str,
    chunk_hashes: list[str],
    tp_size: int = 1,
    put_step: int = 1,
    pcp_size: int = 1,
    dcp_size: int = 1,
    pp_size: int = 1,
    include_layers: bool = False,
    num_layers: int = 0,
    kv_cache_group_id: int = 0,
    cache_family: str = "default",
    prefer_upstream: bool = True,
    with_pcp: bool = False,
) -> list[str]:
    """块 hash 列表 → 全 rank PoolKey 展开（与引擎调度侧查询 key 的枚举
    口径一致）。上游 PoolKey 自定模板；离线镜像的旧模板用 with_pcp 指定。"""
    global _WARNED_MIRROR
    if include_layers and num_layers <= 0:
        raise ValueError("include_layers requires num_layers > 0")
    use_upstream = prefer_upstream and upstream_key_classes() is not None
    if prefer_upstream and not use_upstream and not _WARNED_MIRROR:
        print(
            "WARN: vllm_ascend not importable; using built-in key mirror "
            "(OFFLINE fallback — format may drift from engine)",
            file=sys.stderr,
        )
        _WARNED_MIRROR = True
    # Multiple PCP ranks must remain distinguishable in the legacy mirror.
    mirror_pcp = with_pcp or pcp_size > 1
    head_or_tp_ranks = max(tp_size // max(put_step, 1), 1)
    keys: list[str] = []
    for chunk_hash in chunk_hashes:
        for pcp_rank in range(pcp_size):
            for dcp_rank in range(dcp_size):
                for head_or_tp_rank in range(head_or_tp_ranks):
                    for pp_rank in range(pp_size):
                        if use_upstream:
                            keys.extend(
                                _make_keys_upstream(
                                    model_name,
                                    chunk_hash,
                                    head_or_tp_rank=head_or_tp_rank,
                                    pcp_rank=pcp_rank,
                                    dcp_rank=dcp_rank,
                                    pp_rank=pp_rank,
                                    kv_cache_group_id=kv_cache_group_id,
                                    cache_family=cache_family,
                                    num_layers=num_layers if include_layers else 0,
                                )
                            )
                        elif include_layers:
                            for layer_id in range(num_layers):
                                # LayerPoolKey.to_string 不含 pp_rank
                                keys.append(
                                    KeySpec(
                                        model_name=model_name,
                                        chunk_hash=chunk_hash,
                                        head_or_tp_rank=head_or_tp_rank,
                                        pcp_rank=pcp_rank if mirror_pcp else None,
                                        dcp_rank=dcp_rank,
                                        pp_rank=0,
                                        kv_cache_group_id=kv_cache_group_id,
                                        cache_family=cache_family,
                                        layer_id=layer_id,
                                    ).to_string()
                                )
                        else:
                            keys.append(
                                KeySpec(
                                    model_name=model_name,
                                    chunk_hash=chunk_hash,
                                    head_or_tp_rank=head_or_tp_rank,
                                    pcp_rank=pcp_rank if mirror_pcp else None,
                                    dcp_rank=dcp_rank,
                                    pp_rank=pp_rank,
                                    kv_cache_group_id=kv_cache_group_id,
                                    cache_family=cache_family,
                                ).to_string()
                            )
    return keys


# ---------------------------------------------------------------------------
# 块 hash 链（vllm import，仅容器内）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenBlockChain:
    """一条前缀的满块 hash 链，转十六进制进 PoolKey 之前的原值。

    ``block_hashes`` 是 ``hash_block_tokens`` 的逐块结果。
    ``parent_block_hash`` 是链首块的 parent（前缀从块 0 起则为 None）。
    ``token_ids`` 只含满块覆盖的 token，尾巴不满一块的不进链。
    ``keys_for_tokens`` 仍只用下面 ``hash_token_blocks`` 的十六进制串。
    """

    block_hashes: tuple[object, ...]
    parent_block_hash: object | None
    token_ids: tuple[int, ...]
    block_size: int


def hash_token_block_chain(
    token_ids: tuple[int, ...], block_size: int, hash_algo: str
) -> TokenBlockChain:
    """token 序列 → 满块 hash 链的原值（与引擎同口径，不转十六进制）。

    READY 补发与控制面跟随引擎的 PYTHONHASHSEED。vLLM 0.30.0 已为
    sha256 提供固定默认值；旧 rc1 缺种子时使用随机字节，仍需固定为 0。
    """
    from vllm.utils.hashing import get_hash_fn_by_name
    from vllm.v1.core import kv_cache_utils as ku

    deterministic = hash_algo == "sha256" and hasattr(ku, "resolve_none_hash_seed")
    if not deterministic and os.environ.get("PYTHONHASHSEED") != "0":
        raise IntentInputError(
            "This vLLM version or hash algorithm requires PYTHONHASHSEED=0 "
            "on both the engine and the control plane"
        )
    hash_fn = get_hash_fn_by_name(hash_algo)
    ku.init_none_hash(hash_fn)

    hashes: list = []
    # 链从块 0 起：首块的 parent 是 None（hash_block_tokens 内部才折成 NONE_HASH）
    parent = None
    n_full = (len(token_ids) // block_size) * block_size
    full_tokens = token_ids[:n_full]
    for i in range(0, n_full, block_size):
        chunk = full_tokens[i : i + block_size]
        h = ku.hash_block_tokens(hash_fn, parent, chunk, None)
        hashes.append(h)
        parent = h
    return TokenBlockChain(
        block_hashes=tuple(hashes),
        parent_block_hash=None,
        token_ids=full_tokens,
        block_size=block_size,
    )


def hash_token_blocks(token_ids: tuple[int, ...], block_size: int, hash_algo: str) -> list[str]:
    """token 序列 → 块 hash 的十六进制串（PoolKey 的 chunk hash）。

    原值在 ``hash_token_block_chain``。这里只做进 PoolKey 的那一步转换，
    不把十六进制串当成事件里的 block hash。
    """
    chain = hash_token_block_chain(token_ids, block_size, hash_algo)

    try:  # v0.26 rc1/rc2 布局
        from vllm_ascend.distributed.kv_transfer.kv_pool.ascend_store.config_data import (
            block_hash_to_str,
        )
    except ImportError:  # main 布局
        from vllm_ascend.distributed.kv_transfer.kv_pool.ascend_store.metadata import (
            block_hash_to_str,
        )

    return [block_hash_to_str(h) for h in chain.block_hashes]


# ---------------------------------------------------------------------------
# KeyComputer（引擎适配的 key 计算子件）
# ---------------------------------------------------------------------------


class KeyComputer:
    """前缀 → PoolKey 列表的计算器，持引擎侧展开配置。

    异构 TP：源与目标 TP 不同时按 effective_tp = max(local, peer) 展开
    （key 按较大 rank 数生成，缺侧由复制计划映射回较少 seg）。

    **一个实例 = 一种 (tp_size, peer_tp_size, put_step) 组合**：异构
    展开的 key 口径在构造期定死，换目标 TP / put_step 必须新建实例
    （因此持它的后端实例同样是一对源-目标组合的）。编排层持多组合
    时按组合各建一个后端实例，不要复用。

    异构前提链（缺一环则 effective 空间 key 全 miss）：
    1. 小 TP 当源时，源引擎打 tp_mismatch 补丁（vllm-ascend #15835
       的 rc1 backport；引擎树已含 9f8773ea 则不用），按 effective_tp
       命名写 sub-key。小 TP 当消费者时，坏在 get；
    2. 两端引擎的 PEER_TP_SIZE 都填 max(本机 TP, 对端 TP)，两方向同一
       组值，不要按方向翻成对端。大 TP 端等于自身、mismatch 关掉是对的；
    3. 本类 tp_size 填一侧 TP，peer_tp_size 填另一侧 TP。max 必须等于
       上面的 max。不要把 peer_tp_size 填成引擎环境变量那个 max。
    """

    def __init__(
        self,
        *,
        model_name: str,
        block_size: int = 128,
        tp_size: int = 1,
        peer_tp_size: int | None = None,
        put_step: int = 1,
        hash_algo: str = "sha256",
    ) -> None:
        self.model_name = model_name
        self.block_size = block_size
        self.tp_size = tp_size
        self.peer_tp_size = peer_tp_size
        self.put_step = put_step
        self.hash_algo = hash_algo

    @property
    def effective_tp(self) -> int:
        if self.peer_tp_size and self.peer_tp_size != self.tp_size:
            return max(self.tp_size, self.peer_tp_size)
        return self.tp_size

    def keys_for_tokens(self, token_ids: tuple[int, ...]) -> list[str]:
        """token 序列 → PoolKey 列表（hash 链仅容器内可用）。

        PoolKey 吃十六进制串。事件里的块链用 ``hash_token_block_chain``，
        不要拿本方法的返回值去填 BlockStored。
        """
        hexes = hash_token_blocks(token_ids, self.block_size, self.hash_algo)
        return expand_store_keys(
            model_name=self.model_name,
            chunk_hashes=hexes,
            tp_size=self.effective_tp,
            put_step=self.put_step,
        )

    def expand(self, chunk_hashes: list[str]) -> list[str]:
        """已知块 hash → PoolKey 展开。容器内走上游 PoolKey；不可导入时
        回退内置镜像（offline，stderr 警告）。"""
        return expand_store_keys(
            model_name=self.model_name,
            chunk_hashes=chunk_hashes,
            tp_size=self.effective_tp,
            put_step=self.put_step,
        )

    def build_plan(
        self, keys: list[str], targets: list[str]
    ) -> list[tuple[str, str]]:
        """key → 目标 seg 的映射计划：rank i 的 key → targets[i]。

        异构反向（目标 rank 数 < key 展开的 effective_tp）：eff rank i 归
        targets[i // n_sub]（seg 列表按倍数展开）；其余超界组合直接报错。
        rank 知识（key 格式、TP 配置）全部归本类——存储侧只消费计划，
        不解释 key。

        单 rank（全部 key 都是 rank 0）时 targets 必须恰为一个 seg——
        多余的 seg 被静默忽略意味着 locate 返回了脏列表（同机另一实例的
        seg 混进来），按 fail-loud 原则直接报错，不替调用方猜。
        """
        by_rank = group_keys_by_rank(keys)
        max_rank = max(by_rank) if by_rank else -1
        if max_rank <= 0:
            if not by_rank:
                return []
            if len(targets) != 1:
                raise IntentInputError(
                    f"all keys are rank 0 but {len(targets)} targets given "
                    f"(targets={list(targets)}) — single-rank target should "
                    "resolve to exactly one segment; dirty locate result?"
                )
            return [(k, targets[0]) for k in keys]
        if max_rank >= len(targets):
            local_tp = self.tp_size
            peer_tp = self.peer_tp_size
            eff = max(local_tp, peer_tp or 0)
            n_sub = eff // local_tp if local_tp else 1
            if (
                peer_tp
                and peer_tp > local_tp
                and local_tp > 0
                and eff % local_tp == 0
                and len(targets) == local_tp
                and max_rank == eff - 1
            ):
                targets = [targets[i // n_sub] for i in range(eff)]
            else:
                raise IntentInputError(
                    f"key rank max={max_rank} but only {len(targets)} targets "
                    f"(need targets[0..{max_rank}])"
                )
        unknown = [r for r in by_rank if r < 0 or r >= len(targets)]
        if unknown:
            raise IntentInputError(f"ranks out of range for targets: {unknown}")
        if len(targets) > max_rank + 1:
            extra = list(targets[max_rank + 1 :])
            raise IntentInputError(
                f"extra segments beyond rank {max_rank}: {extra}"
            )
        return [(k, targets[parse_key_rank(k)]) for k in keys]


def load_keys_file(path: str) -> list[str]:
    """从 dump 文件读 PoolKey（一行一个；# 起注释行）。调试用。"""
    keys: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                keys.append(line)
    return keys
