"""kvcm.engines.vllm.keys 单元检查。

纯字符串用例随处可跑；``test_upstream_parity`` 是容器内漂移哨兵：内置
离线镜像与真实 vllm-ascend PoolKey 逐字节比对——变红 = 上游改了 key 格
式、镜像回退已过时（更新 KeySpec 或删掉回退）。容器外自动跳过。
"""

from __future__ import annotations

import hashlib
import os
import pickle
import sys
import tempfile
from dataclasses import fields
from importlib.util import find_spec
from types import SimpleNamespace

import pytest

from kvcm.engines.vllm import keys as km
from kvcm.engines.vllm.keys import (
    KeySpec,
    expand_store_keys,
    group_keys_by_rank,
    load_keys_file,
    parse_key_rank,
)
from kvcm.ops.base import IntentInputError


def test_pool_key_format() -> None:
    s = KeySpec(model_name="qwen", chunk_hash="abc").to_string()
    assert s == (
        "qwen@dcp:0@head_or_tp_rank:0@pp_rank:0"
        "@group:0@cache_role:kv@cache_family:default@abc"
    )


def test_layer_key_format() -> None:
    s = KeySpec(model_name="qwen", chunk_hash="abc", layer_id=3).to_string()
    assert "@layer_id:3@" in s
    assert "@pp_rank:" not in s
    assert "@pcp:" not in s


@pytest.mark.parametrize("layerwise", [True, False])
def test_mirror_pcp_templates(layerwise):
    def keys(with_pcp=False, pcp_size=1):
        return expand_store_keys(
            model_name="qwen",
            chunk_hashes=["abc"],
            tp_size=1,
            pcp_size=pcp_size,
            with_pcp=with_pcp,
            prefer_upstream=False,
            include_layers=layerwise,
            num_layers=1,
        )

    (modern,) = keys()
    assert modern.startswith("qwen@dcp:0@")
    assert keys(with_pcp=True) == [modern.replace("@dcp:", "@pcp:0@dcp:")]
    assert keys(pcp_size=2) == [
        modern.replace("@dcp:", f"@pcp:{r}@dcp:") for r in range(2)
    ]


def test_expand_tp2() -> None:
    keys = expand_store_keys(
        model_name="qwen", chunk_hashes=["h0"], tp_size=2, prefer_upstream=False
    )
    assert len(keys) == 2
    assert "head_or_tp_rank:0" in keys[0]
    assert "head_or_tp_rank:1" in keys[1]


def test_expand_tp4_two_blocks() -> None:
    keys = expand_store_keys(
        model_name="qwen", chunk_hashes=["h0", "h1"], tp_size=4, prefer_upstream=False
    )
    assert len(keys) == 8
    by = group_keys_by_rank(keys)
    assert list(by) == [0, 1, 2, 3]
    assert all(len(v) == 2 for v in by.values())


def test_parse_and_group() -> None:
    keys = expand_store_keys(
        model_name="qwen", chunk_hashes=["h0"], tp_size=2, prefer_upstream=False
    )
    assert parse_key_rank(keys[0]) == 0
    assert parse_key_rank(keys[1]) == 1
    by = group_keys_by_rank(keys)
    assert by[0] == [keys[0]]
    assert by[1] == [keys[1]]


def test_expand_layerwise() -> None:
    keys = expand_store_keys(
        model_name="qwen",
        chunk_hashes=["h0"],
        include_layers=True,
        num_layers=2,
        prefer_upstream=False,
    )
    assert len(keys) == 2
    assert all("@layer_id:" in k for k in keys)


def test_load_keys_file() -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("# comment\n\nkey_a\n  key_b  \n")
        path = f.name
    try:
        assert load_keys_file(path) == ["key_a", "key_b"]
    finally:
        os.unlink(path)


def test_key_computer_expand() -> None:
    kc = km.KeyComputer(model_name="qwen", tp_size=2)
    keys = kc.expand(["h0"])
    assert len(keys) == 2
    assert parse_key_rank(keys[0]) == 0
    # 异构 TP：peer 更大则按 peer 展开
    kc_h = km.KeyComputer(model_name="qwen", tp_size=2, peer_tp_size=4)
    assert kc_h.effective_tp == 4
    assert len(kc_h.expand(["h0"])) == 4


# ---------------------------------------------------------------------------
# KeyComputer.build_plan（key → 目标 seg 映射；rank 知识归引擎侧）
# ---------------------------------------------------------------------------


def test_plan_tp1_single_seg() -> None:
    kc = km.KeyComputer(model_name="qwen", tp_size=1)
    keys = kc.expand(["h0"])
    assert kc.build_plan(keys, ["10.0.0.1:5001"]) == [
        (k, "10.0.0.1:5001") for k in keys
    ]


def test_plan_single_rank_extra_targets_fails() -> None:
    """单 rank key + 多 targets：多余 seg 静默被吞 = locate 返回脏列表，
    必须报错而不是替调用方猜（fail loud）。"""
    kc = km.KeyComputer(model_name="qwen", tp_size=1)
    keys = kc.expand(["h0"])
    with pytest.raises(IntentInputError, match="rank 0 but 2 targets"):
        kc.build_plan(keys, ["10.0.0.1:5001", "10.0.0.1:5002"])


def test_plan_tp2_rank_mapped() -> None:
    kc = km.KeyComputer(model_name="qwen", tp_size=2)
    keys = kc.expand(["h0"])
    plan = kc.build_plan(keys, ["10.0.0.1:5001", "10.0.0.1:5002"])
    assert plan[0] == (keys[0], "10.0.0.1:5001")
    assert plan[1] == (keys[1], "10.0.0.1:5002")


def test_plan_extra_segments_fail_after_rank_cover() -> None:
    """多 rank 时多出来的 seg 不能静默忽略。异构折算仍刚好覆盖。"""
    kc = km.KeyComputer(model_name="qwen", tp_size=2)
    keys = kc.expand(["h0"])
    with pytest.raises(IntentInputError, match="extra segments"):
        kc.build_plan(keys, ["10.0.0.1:1", "10.0.0.1:2", "10.0.0.1:3"])


def test_plan_hetero_reverse_expands() -> None:
    """peer 4 > 目标 2：eff rank i → targets[i//2]（seg 列表按倍展开）。"""
    kc = km.KeyComputer(model_name="qwen", tp_size=2, peer_tp_size=4)
    keys = kc.expand(["h0"])  # 经 effective_tp=4 展开
    plan = kc.build_plan(keys, ["10.0.0.1:5001", "10.0.0.1:5002"])
    expect = ["10.0.0.1:5001", "10.0.0.1:5001", "10.0.0.1:5002", "10.0.0.1:5002"]
    assert [seg for _, seg in plan] == expect


def test_plan_rank_overflow_fails() -> None:
    kc = km.KeyComputer(model_name="qwen", tp_size=2)  # 无 peer → 不展开
    keys = km.expand_store_keys(
        model_name="qwen", chunk_hashes=["h0"], tp_size=4, prefer_upstream=False
    )
    with pytest.raises(IntentInputError, match="rank max=3"):
        kc.build_plan(keys, ["10.0.0.1:5001", "10.0.0.1:5002"])


@pytest.mark.parametrize("seed", [None, "0", "123"])
def test_control_and_index_seed(monkeypatch, seed):
    if seed is None:
        monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    else:
        monkeypatch.setenv("PYTHONHASHSEED", seed)
    ku = SimpleNamespace()

    def sha256(obj):
        return hashlib.sha256(pickle.dumps(obj, protocol=5)).digest()

    def init(fn):
        ku.root = fn(os.getenv("PYTHONHASHSEED", "vllm-none-hash"))

    ku.init_none_hash = init
    ku.hash_block_tokens = lambda fn, parent, ids, extra: fn(
        (parent or ku.root, ids, extra)
    )
    monkeypatch.setitem(sys.modules, "vllm.v1.core", SimpleNamespace(kv_cache_utils=ku))
    monkeypatch.setitem(
        sys.modules,
        "vllm.utils.hashing",
        SimpleNamespace(get_hash_fn_by_name=lambda _: sha256),
    )
    tokens = tuple(range(256))
    if seed != "0":
        with pytest.raises(IntentInputError, match="PYTHONHASHSEED"):
            km.hash_token_block_chain(tokens, 128, "sha256")
    ku.resolve_none_hash_seed = lambda _: os.getenv("PYTHONHASHSEED", "vllm-none-hash")
    layout = km.IndexLayout(
        "p", "qwen", "v1", 128, 2, hash_seed=seed or "vllm-none-hash"
    )
    published = km.hash_token_block_chain(tokens, 128, "sha256")
    assert list(published.block_hashes) == layout.hash_chain(list(tokens))


def test_upstream_parity() -> None:
    """容器内哨兵：镜像必须与上游 PoolKey 逐字节一致。"""
    if find_spec("vllm_ascend") is None:
        pytest.skip("vllm_ascend not installed (offline)")
    classes = km.upstream_key_classes()
    assert classes is not None, (
        "vllm_ascend is installed but PoolKey failed to load. "
        "For multiple platform plugins rerun with VLLM_PLUGINS=ascend."
    )
    with_pcp = any(f.name == "pcp_rank" for f in fields(classes[0]))
    for tp, step in [(1, 1), (2, 1), (4, 1), (4, 2), (4, 4)]:
        up = expand_store_keys(
            model_name="qwen",
            chunk_hashes=["h0", "h1"],
            tp_size=tp,
            put_step=step,
            prefer_upstream=True,
        )
        mir = expand_store_keys(
            model_name="qwen",
            chunk_hashes=["h0", "h1"],
            tp_size=tp,
            put_step=step,
            prefer_upstream=False,
            with_pcp=with_pcp,
        )
        assert up == mir, (
            f"DRIFT: upstream PoolKey != builtin mirror (tp={tp} put_step={step})\n"
            f"upstream={up}\nmirror ={mir}\n"
            "-> update KeySpec (or drop the offline fallback)"
        )
    up_l = expand_store_keys(
        model_name="qwen",
        chunk_hashes=["h0"],
        tp_size=2,
        include_layers=True,
        num_layers=2,
        prefer_upstream=True,
    )
    mir_l = expand_store_keys(
        model_name="qwen",
        chunk_hashes=["h0"],
        tp_size=2,
        include_layers=True,
        num_layers=2,
        prefer_upstream=False,
        with_pcp=with_pcp,
    )
    assert up_l == mir_l, f"DRIFT (layerwise): upstream={up_l}\nmirror={mir_l}"
