"""DeepInfer 双池核心存储（store.py）CPU 离线单测。

覆盖：配置向后兼容、key 编码与 layout-id 隔离、跨用户共享、SWA 128-token 边界对齐、
双命中/部分命中/有界重放/仅 SWA 命中不复用/多分片完整性、FakeStorageBackend 配额 LRU
淘汰与故障注入、读写异常优雅降级、多线程并发安全。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import sys
import threading

import pytest

import kvcm.engines.deepinfer as deepinfer_pkg
from kvcm.engines.deepinfer.store import (
    DEFAULT_SHARED_SCOPE,
    KEY_SCHEMA_VERSION,
    PAGE_SIZE,
    DeepInferConfig,
    DualPoolStore,
    FakeStorageBackend,
    KeyNamespace,
    MooncakeDramStore,
    MooncakePoolConfig,
    RecoveryMode,
    StorageBackend,
    StorageQuotaError,
    StorageSizeMismatchError,
    StorageUnavailableError,
    block_keys_for_tokens,
    compute_layout_id,
    compute_swa_checkpoint,
    encode_block_key,
    encode_swa_key,
    hash_block_prefix_chain,
    swa_keys_for_tokens,
)

pytestmark = pytest.mark.smoke


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _tokens(length: int, *, seed: int = 0) -> list[int]:
    return [seed * 100_000 + i for i in range(length)]


def _payload(tag: str, size: int) -> bytes:
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    repeats = (size // len(digest)) + 1
    return (digest * repeats)[:size]


def _make_namespace(
    *,
    model_revision: str = "deepseek-v4.1-flash@rev1",
    layout_id: str | None = None,
    scope: str = DEFAULT_SHARED_SCOPE,
    adapter_id: str | None = None,
    extra_salt: str | None = None,
) -> KeyNamespace:
    lid = layout_id or compute_layout_id(
        layout_version="native-v1",
        dtype="fp4_mxfp8",
        quantization="mxfp8_swa",
        padding="pad6",
        layer_group="enc20",
        parallel_sharding="ep8_cp1",
    )
    return KeyNamespace(
        model_revision=model_revision,
        layout_id=lid,
        scope=scope,
        adapter_id=adapter_id,
        extra_salt=extra_salt,
    )


def _make_dual_store(
    *,
    block_capacity: int | None = None,
    swa_capacity: int | None = None,
    namespace: KeyNamespace | None = None,
    page_size: int = PAGE_SIZE,
    swa_window: int = PAGE_SIZE,
) -> tuple[DualPoolStore, FakeStorageBackend, FakeStorageBackend]:
    block_backend = FakeStorageBackend(capacity_bytes=block_capacity, name="block-pool")
    swa_backend = FakeStorageBackend(capacity_bytes=swa_capacity, name="swa-pool")
    store = DualPoolStore(
        block_store=block_backend,
        swa_store=swa_backend,
        namespace=namespace or _make_namespace(),
        page_size=page_size,
        swa_window=swa_window,
    )
    return store, block_backend, swa_backend


def _build_block_pages(
    seq_len: int,
    shards: dict[str, int],
    *,
    tag_prefix: str = "req",
    page_size: int = PAGE_SIZE,
) -> dict[int, dict[str, bytes]]:
    n_pages = seq_len // page_size
    return {
        p: {s: _payload(f"{tag_prefix}:blk:p{p}:{s}", sz) for s, sz in shards.items()}
        for p in range(n_pages)
    }


def _build_swa_shards(
    anchor: int,
    shards: dict[str, int],
    *,
    tag_prefix: str = "req",
) -> dict[str, bytes]:
    return {s: _payload(f"{tag_prefix}:swa:a{anchor}:{s}", sz) for s, sz in shards.items()}


# ---------------------------------------------------------------------------
# 1. 配置、接口向后兼容与隔离边界
# ---------------------------------------------------------------------------


def test_config_backward_compatibility_and_validation() -> None:
    blk = MooncakePoolConfig(master_address="127.0.0.1:50051")
    swa = MooncakePoolConfig(master_address="127.0.0.1:50052", segment_bytes=512 * 1024**2)
    assert blk.segment_bytes == 1024**3
    assert blk.metadata_server == "P2PHANDSHAKE"

    cfg = DeepInferConfig(block=blk, swa=swa)
    assert cfg.block is blk
    assert cfg.swa is swa

    with pytest.raises(ValueError, match="different master addresses"):
        DeepInferConfig(block=blk, swa=MooncakePoolConfig(master_address="127.0.0.1:50051"))

    for bad_addr in ("", "   ", " 127.0.0.1:50051"):
        with pytest.raises(ValueError, match="master_address"):
            MooncakePoolConfig(master_address=bad_addr)

    for bad_seg in (0, -1, True, False):
        with pytest.raises(ValueError, match="segment_bytes"):
            MooncakePoolConfig(master_address="127.0.0.1:50051", segment_bytes=bad_seg)  # type: ignore[arg-type]


def test_mooncake_dram_store_placeholder_and_package_isolation() -> None:
    placeholder = MooncakeDramStore(MooncakePoolConfig(master_address="127.0.0.1:50051"))
    assert isinstance(placeholder, StorageBackend)
    with pytest.raises(NotImplementedError):
        placeholder.put("k", memoryview(b"abc"))
    with pytest.raises(NotImplementedError):
        placeholder.get_into("k", memoryview(bytearray(3)))
    with pytest.raises(NotImplementedError):
        placeholder.exists("k")

    # 导出完备且不拉起 kvcm daemon / ledger / mooncake 运行时。
    for sym in ("StorageBackend", "MooncakePoolConfig", "DeepInferConfig", "DualPoolStore", "FakeStorageBackend"):
        assert hasattr(deepinfer_pkg, sym)
    assert "mooncake" not in sys.modules


def test_dual_pool_store_rejects_shared_backend_instance() -> None:
    shared = FakeStorageBackend(name="single")
    with pytest.raises(ValueError, match="distinct"):
        DualPoolStore(block_store=shared, swa_store=shared, namespace=_make_namespace())


# ---------------------------------------------------------------------------
# 2. Key 编码、layout-id 隔离与跨用户/跨会话共享
# ---------------------------------------------------------------------------


def test_key_format_determinism_and_no_raw_prompt_leak() -> None:
    ns = _make_namespace(model_revision="v4.1/flash~rc1", scope="shared/prod")
    toks = [9999991, 9999992] + _tokens(254, seed=3)
    blk_keys = block_keys_for_tokens(ns, toks, shards=("shard0",))
    assert len(blk_keys) == 2

    k0 = blk_keys[0]["shard0"]
    parts = k0.split("/")
    assert len(parts) == 8
    assert parts[0] == "deepinfer"
    assert parts[1] == KEY_SCHEMA_VERSION
    assert parts[2] == "shared%2Fprod"
    assert parts[3] == "v4.1%2Fflash%7Erc1"
    assert parts[4] == ns.layout_id
    assert parts[5] == "block"
    assert parts[6] == "shard0"
    assert parts[7].startswith("p0-")
    # 原始 token 不得出现在 key 中。
    assert "9999991" not in k0
    assert "9999992" not in k0

    # 同一输入多次计算完全确定。
    assert block_keys_for_tokens(ns, toks, shards=("shard0",)) == blk_keys

    anchor, swa_keys = swa_keys_for_tokens(ns, toks + [42], shards=("shard0",))
    assert anchor == 256
    swa_parts = swa_keys["shard0"].split("/")
    assert len(swa_parts) == 8
    assert swa_parts[5] == "swa"
    assert swa_parts[7].startswith("a256-w128-v128-")


def test_chained_prefix_hash_and_swa_binds_full_prefix_not_just_window() -> None:
    ns = _make_namespace()
    shared_tail = _tokens(128, seed=9)
    seq_a = _tokens(128, seed=1) + shared_tail + [7]
    seq_b = _tokens(128, seed=2) + shared_tail + [7]

    keys_a = block_keys_for_tokens(ns, seq_a, shards=("s0",))
    keys_b = block_keys_for_tokens(ns, seq_b, shards=("s0",))
    # 第 2 页 token 相同，但前缀不同 → page 1 key 必须不同。
    assert keys_a[0]["s0"] != keys_b[0]["s0"]
    assert keys_a[1]["s0"] != keys_b[1]["s0"]

    # SWA checkpoint 末尾 128 token 完全相同，但前半段前缀不同 → SWA key 必须不同。
    anchor_a, swa_a = swa_keys_for_tokens(ns, seq_a, shards=("s0",))
    anchor_b, swa_b = swa_keys_for_tokens(ns, seq_b, shards=("s0",))
    assert anchor_a == anchor_b == 256
    assert swa_a["s0"] != swa_b["s0"]

    # 同一前缀不同 valid_len / window_size 也必须隔离。
    h0 = hash_block_prefix_chain(seq_a)[1]
    assert encode_swa_key(ns, anchor=256, prefix_hash=h0, window_size=128, valid_len=128, shard="s0") != (
        encode_swa_key(ns, anchor=256, prefix_hash=h0, window_size=128, valid_len=64, shard="s0")
    )
    assert encode_swa_key(ns, anchor=256, prefix_hash=h0, window_size=128, valid_len=128, shard="s0") != (
        encode_swa_key(ns, anchor=256, prefix_hash=h0, window_size=256, valid_len=128, shard="s0")
    )


def test_cross_user_and_cross_session_prefix_sharing() -> None:
    block_backend = FakeStorageBackend(name="block")
    swa_backend = FakeStorageBackend(name="swa")
    ns = _make_namespace(scope="shared")

    # 模拟用户 A / 会话 1 与用户 B / 会话 2 各自持独立 DualPoolStore 连接到同一双池。
    user_a_store = DualPoolStore(block_store=block_backend, swa_store=swa_backend, namespace=ns)
    user_b_store = DualPoolStore(block_store=block_backend, swa_store=swa_backend, namespace=ns)

    blk_sizes = {"s0": 64}
    swa_sizes = {"s0": 96}
    shared_prefix = _tokens(256, seed=10)
    req_a = shared_prefix + [111, 112, 113]
    req_b = shared_prefix + [999, 998, 997, 996]

    save_res = user_a_store.save(
        req_a,
        block_pages=_build_block_pages(len(req_a), blk_sizes, tag_prefix="userA"),
        swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="userA"),
    )
    assert save_res.ok
    assert save_res.swa_checkpoint_anchor == 256

    plan_b = user_b_store.load(req_b, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_b.mode is RecoveryMode.FULL_HIT
    assert plan_b.hit_tokens == 256
    assert plan_b.compute_start == 256
    assert plan_b.unhit_tokens == 4
    assert plan_b.swa_hit is True
    assert bytes(plan_b.block_payloads[0]["s0"]) == _payload("userA:blk:p0:s0", 64)
    assert bytes(plan_b.block_payloads[1]["s0"]) == _payload("userA:blk:p1:s0", 64)
    assert bytes(plan_b.swa_payloads["s0"]) == _payload("userA:swa:a256:s0", 96)


def test_layout_id_scope_revision_adapter_isolation() -> None:
    block_backend = FakeStorageBackend(name="block")
    swa_backend = FakeStorageBackend(name="swa")
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}

    base_layout = compute_layout_id(layout_version="v1", dtype="fp4", quantization="mxfp8", parallel_sharding="ep8")
    diff_dtype = compute_layout_id(layout_version="v1", dtype="bf16", quantization="mxfp8", parallel_sharding="ep8")
    diff_shard = compute_layout_id(layout_version="v1", dtype="fp4", quantization="mxfp8", parallel_sharding="ep16")
    diff_extra = compute_layout_id(
        layout_version="v1", dtype="fp4", quantization="mxfp8", parallel_sharding="ep8", extra={"ring": "v2"}
    )
    assert len({base_layout, diff_dtype, diff_shard, diff_extra}) == 4

    base_ns = KeyNamespace(model_revision="v4.1@sha1", layout_id=base_layout, scope="shared")
    writer = DualPoolStore(block_store=block_backend, swa_store=swa_backend, namespace=base_ns)
    toks = _tokens(260, seed=5)
    assert writer.save(
        toks,
        block_pages=_build_block_pages(len(toks), blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok

    isolated_namespaces = [
        KeyNamespace(model_revision="v4.1@sha1", layout_id=diff_dtype, scope="shared"),
        KeyNamespace(model_revision="v4.1@sha1", layout_id=diff_shard, scope="shared"),
        KeyNamespace(model_revision="v4.1@sha1", layout_id=diff_extra, scope="shared"),
        KeyNamespace(model_revision="v4.1@sha2", layout_id=base_layout, scope="shared"),
        KeyNamespace(model_revision="v4.1@sha1", layout_id=base_layout, scope="tenant-isolated"),
        KeyNamespace(model_revision="v4.1@sha1", layout_id=base_layout, scope="shared", adapter_id="lora-a"),
        KeyNamespace(model_revision="v4.1@sha1", layout_id=base_layout, scope="shared", extra_salt="tok-v2"),
    ]
    # 含 "~" 的 model_revision 不会与 adapter/extra_salt 拼接后的 revision_segment 碰撞。
    with_adapter = KeyNamespace(model_revision="m", layout_id=base_layout, adapter_id="a")
    spoofed = KeyNamespace(model_revision=with_adapter.revision_segment, layout_id=base_layout)
    assert spoofed.revision_segment != with_adapter.revision_segment
    for other_ns in isolated_namespaces:
        reader = DualPoolStore(block_store=block_backend, swa_store=swa_backend, namespace=other_ns)
        plan = reader.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
        assert plan.mode is RecoveryMode.FULL_RECOMPUTE
        assert plan.hit_tokens == 0
        assert not plan.degraded


# ---------------------------------------------------------------------------
# 3. SWA checkpoint 边界长度对齐：C = ((L - 1) // 128) * 128
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seq_len", "expected_anchor"),
    [
        (0, None),
        (1, None),
        (2, None),
        (127, None),
        (128, None),
        (129, 128),
        (130, 128),
        (255, 128),
        (256, 128),
        (257, 256),
        (384, 256),
        (385, 384),
        (512, 384),
        (513, 512),
    ],
)
def test_swa_checkpoint_alignment_boundaries(seq_len: int, expected_anchor: int | None) -> None:
    assert compute_swa_checkpoint(seq_len) == expected_anchor
    # 中间 chunk 任何长度都不保存 SWA。
    assert compute_swa_checkpoint(seq_len, is_last_chunk=False) is None


def test_boundary_lengths_save_and_load_behavior() -> None:
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}

    # L = 0, 1, 127: 既无完整 block 页也无 SWA checkpoint。
    for length in (0, 1, 127):
        store, blk_be, swa_be = _make_dual_store()
        toks = _tokens(length, seed=1)
        res = store.save(toks, block_pages={}, swa_shards=_build_swa_shards(128, swa_sizes))
        assert res.ok
        assert res.block_objects_written == 0
        assert res.swa_checkpoint_anchor is None
        assert res.swa_skipped_reason == "below_alignment_threshold"
        assert blk_be.object_count == 0
        assert swa_be.object_count == 0
        plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
        assert plan.mode is RecoveryMode.FULL_RECOMPUTE
        assert plan.unhit_tokens == length

    # L = 128: 可写 page 0，但 SWA 对齐点 C = 0 < 128 不写；读同长度 128 需留最后 1 token，不能命中。
    store, blk_be, swa_be = _make_dual_store()
    toks128 = _tokens(128, seed=2)
    res128 = store.save(
        toks128,
        block_pages=_build_block_pages(128, blk_sizes),
        swa_shards=_build_swa_shards(128, swa_sizes),
    )
    assert res128.block_objects_written == 1
    assert res128.swa_checkpoint_anchor is None
    assert swa_be.object_count == 0
    plan128 = store.load(toks128, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan128.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan128.hit_tokens == 0
    # 同一前缀延长到 L = 129 时可命中 page 0，但因 SWA 未写而走 bounded replay [0, 128) + [128, 129)。
    plan129 = store.load(toks128 + [777], block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan129.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan129.hit_tokens == 128
    assert plan129.replay_start == 0
    assert plan129.replay_end == 128
    assert plan129.unhit_start == 128
    assert plan129.unhit_tokens == 1
    assert plan129.overwrite_hit_blocks is False

    # L = 129: 写 page 0 + SWA@128；读 L = 129 精确 FULL_HIT（留最后 1 token）。
    store, blk_be, swa_be = _make_dual_store()
    toks129 = _tokens(129, seed=3)
    res129 = store.save(
        toks129,
        block_pages=_build_block_pages(129, blk_sizes),
        swa_shards=_build_swa_shards(128, swa_sizes),
    )
    assert res129.block_objects_written == 1
    assert res129.swa_checkpoint_anchor == 128
    assert res129.swa_objects_written == 1
    plan = store.load(toks129, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.FULL_HIT
    assert plan.hit_tokens == 128
    assert plan.compute_start == 128
    assert plan.unhit_tokens == 1

    # L = 256: 写 2 个 block 页 + SWA@128；读 L = 256 最多命中 128（留至少 1 token）。
    store, blk_be, swa_be = _make_dual_store()
    toks256 = _tokens(256, seed=4)
    res256 = store.save(
        toks256,
        block_pages=_build_block_pages(256, blk_sizes),
        swa_shards=_build_swa_shards(128, swa_sizes),
    )
    assert res256.block_objects_written == 2
    assert res256.swa_checkpoint_anchor == 128
    plan256 = store.load(toks256, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan256.mode is RecoveryMode.FULL_HIT
    assert plan256.hit_tokens == 128
    assert plan256.unhit_tokens == 128
    # 延长到 L = 257 时命中 2 页（256），但 SWA 只存了 @128 没有 @256 → bounded replay [128, 256)。
    plan257 = store.load(toks256 + [888], block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan257.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan257.hit_tokens == 256
    assert plan257.replay_start == 128
    assert plan257.replay_end == 256
    assert plan257.unhit_tokens == 1


def test_intermediate_chunk_skips_swa_and_decode_explicit_anchor() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=7)

    # 中间 prefill chunk：可存 block，但绝不存 SWA。
    mid = store.save(
        toks[:256],
        block_pages=_build_block_pages(256, blk_sizes),
        swa_shards=_build_swa_shards(128, swa_sizes),
        is_last_chunk=False,
    )
    assert mid.ok
    assert mid.block_objects_written == 2
    assert mid.swa_checkpoint_anchor is None
    assert mid.swa_skipped_reason == "not_last_chunk"
    assert swa_be.object_count == 0

    # Decode 结束显式传最新已完成副本锚点（256），不直接用 ring 尾指针（300）。
    dec = store.save(
        toks,
        block_pages={},
        swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="dec"),
        swa_anchor=256,
    )
    assert dec.ok
    assert dec.swa_checkpoint_anchor == 256
    assert dec.swa_objects_written == 1

    plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.FULL_HIT
    assert plan.hit_tokens == 256
    assert bytes(plan.swa_payloads["s0"]) == _payload("dec:swa:a256:s0", 48)

    # 非对齐锚点或越界锚点直接报错。
    with pytest.raises(ValueError, match="multiple of page_size"):
        store.save(toks, swa_shards=_build_swa_shards(256, swa_sizes), swa_anchor=260)
    with pytest.raises(ValueError, match="exceeds seq_len"):
        store.save(toks, swa_shards=_build_swa_shards(384, swa_sizes), swa_anchor=384)


# ---------------------------------------------------------------------------
# 4. 读取恢复状态机：部分前缀命中、有界重放、SWA 单独命中不复用、多分片、max_hit_tokens
# ---------------------------------------------------------------------------


def test_bounded_replay_example_512_preserves_hit_blocks_and_no_overwrite() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 64}
    swa_sizes = {"s0": 80}

    # 写入 513 token（4 个 block 页 [0, 512) + SWA@512）。
    toks_init = _tokens(513, seed=11)
    orig_blocks = _build_block_pages(513, blk_sizes, tag_prefix="orig")
    assert store.save(
        toks_init,
        block_pages=orig_blocks,
        swa_shards=_build_swa_shards(512, swa_sizes, tag_prefix="orig"),
    ).ok

    # 淘汰 SWA 池中的 checkpoint，保留 block 池。
    swa_be.clear()
    assert blk_be.object_count == 4
    assert swa_be.object_count == 0

    # 新请求长度 650，按 YOCO 上限 max_hit_tokens = 650 - 134 = 516 → 有效前缀上限 512。
    toks_next = toks_init[:512] + _tokens(138, seed=99)
    plan = store.load(
        toks_next,
        block_shard_sizes=blk_sizes,
        swa_shard_sizes=swa_sizes,
        max_hit_tokens=len(toks_next) - 134,
    )
    assert plan.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan.hit_tokens == 512
    assert plan.hit_pages == 4
    assert plan.swa_hit is False
    assert plan.swa_checkpoint_anchor is None
    assert plan.replay_start == 384
    assert plan.replay_end == 512
    assert plan.replay_tokens == 128
    assert plan.compute_start == 384
    assert plan.unhit_start == 512
    assert plan.unhit_tokens == 138
    assert plan.overwrite_hit_blocks is False
    assert plan.preserved_block_tokens == 512
    assert set(plan.block_payloads.keys()) == {0, 1, 2, 3}
    assert plan.swa_payloads == {}
    for p in range(4):
        assert bytes(plan.block_payloads[p]["s0"]) == orig_blocks[p]["s0"]

    # 重放后写回：即使调用方传入全量页字典，skip_prefix_pages=plan.hit_pages 保护 [0..3] 不被覆写，
    # 仅写入新计算的 page 4（[512, 640)）和新的 SWA@640。
    mutated_all_pages = _build_block_pages(len(toks_next), blk_sizes, tag_prefix="replayed_must_not_overwrite")
    save_after = store.save(
        toks_next,
        block_pages=mutated_all_pages,
        swa_shards=_build_swa_shards(640, swa_sizes, tag_prefix="rebuilt"),
        skip_prefix_pages=plan.hit_pages,
    )
    assert save_after.ok
    assert save_after.block_pages_attempted == 1
    assert save_after.block_objects_written == 1
    assert save_after.swa_checkpoint_anchor == 640

    # 验证 [0..3] 仍为原始 block KV，page 4 与 SWA@640 已更新。
    verify_plan = store.load(
        toks_next + [1],
        block_shard_sizes=blk_sizes,
        swa_shard_sizes=swa_sizes,
    )
    assert verify_plan.mode is RecoveryMode.FULL_HIT
    assert verify_plan.hit_tokens == 640
    for p in range(4):
        assert bytes(verify_plan.block_payloads[p]["s0"]) == orig_blocks[p]["s0"]
    assert bytes(verify_plan.block_payloads[4]["s0"]) == mutated_all_pages[4]["s0"]
    assert bytes(verify_plan.swa_payloads["s0"]) == _payload("rebuilt:swa:a640:s0", 80)


def test_partial_prefix_hit_with_downstream_swa_triggers_bounded_replay() -> None:
    store, _, _ = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}

    # 先存 520 token（pages 0..3 + SWA@512）。
    toks_a = _tokens(520, seed=21)
    assert store.save(
        toks_a,
        block_pages=_build_block_pages(520, blk_sizes),
        swa_shards=_build_swa_shards(512, swa_sizes),
    ).ok

    # 请求 B 与 A 共享前 384 token（pages 0..2），在第 385 个 token 分叉；SWA@384 不存在 → bounded replay。
    toks_b = toks_a[:384] + _tokens(116, seed=22)
    plan = store.load(toks_b, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan.hit_tokens == 384
    assert plan.hit_pages == 3
    assert plan.replay_start == 256
    assert plan.replay_end == 384
    assert plan.compute_start == 256
    assert plan.unhit_start == 384
    assert plan.unhit_tokens == 116
    assert plan.overwrite_hit_blocks is False


def test_swa_only_hit_without_block_is_never_reused() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=31)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok
    blk_be.clear()
    assert blk_be.object_count == 0
    assert swa_be.object_count == 1

    plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan.hit_tokens == 0
    assert plan.swa_hit is False
    assert plan.swa_payloads == {}
    assert plan.block_payloads == {}
    assert plan.compute_start == 0
    assert plan.unhit_tokens == 300
    assert not plan.degraded
    # 即使并发预取已经命中了 SWA 池，最终门禁也必须丢弃，禁止单独复用 SWA。
    assert swa_be.stats().get_hits == 1
    assert swa_be.stats().get_misses == 0


def test_multi_shard_completeness_for_block_and_swa() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"tp0": 32, "tp1": 40}
    swa_sizes = {"tp0": 48, "tp1": 56}
    toks = _tokens(300, seed=41)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok

    # 删除 SWA 的 tp1 → SWA 不完整，不能拼接残缺 SWA，降为 BOUNDED_REPLAY。
    _, swa_keys = swa_keys_for_tokens(store.namespace, toks, shards=("tp0", "tp1"))
    assert swa_be.delete(swa_keys["tp1"])
    plan_swa_partial = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_swa_partial.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan_swa_partial.hit_tokens == 256
    assert plan_swa_partial.swa_hit is False
    assert plan_swa_partial.swa_payloads == {}

    # 再删除 block page 1 的 tp1 → 最长连续完整前缀截断为 page 0（128 tokens），page 1 的 tp0 必须丢弃。
    blk_keys = block_keys_for_tokens(store.namespace, toks, shards=("tp0", "tp1"))
    assert blk_be.delete(blk_keys[1]["tp1"])
    plan_blk_partial = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_blk_partial.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan_blk_partial.hit_tokens == 128
    assert plan_blk_partial.hit_pages == 1
    assert set(plan_blk_partial.block_payloads.keys()) == {0}
    assert set(plan_blk_partial.block_payloads[0].keys()) == {"tp0", "tp1"}


def test_custom_staging_buffer_factory_zero_copy() -> None:
    store, _, _ = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(260, seed=51)
    assert store.save(
        toks,
        block_pages=_build_block_pages(260, blk_sizes, tag_prefix="zc"),
        swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="zc"),
    ).ok

    blk_arena = bytearray(2 * 32)
    swa_arena = bytearray(48)

    def blk_factory(page_idx: int, _shard: str, size: int) -> memoryview:
        start = page_idx * size
        return memoryview(blk_arena)[start : start + size]

    def swa_factory(_anchor: int, _shard: str, size: int) -> memoryview:
        return memoryview(swa_arena)[:size]

    plan = store.load(
        toks,
        block_shard_sizes=blk_sizes,
        swa_shard_sizes=swa_sizes,
        block_buffer_factory=blk_factory,
        swa_buffer_factory=swa_factory,
    )
    assert plan.mode is RecoveryMode.FULL_HIT
    assert bytes(blk_arena[:32]) == _payload("zc:blk:p0:s0", 32)
    assert bytes(blk_arena[32:64]) == _payload("zc:blk:p1:s0", 32)
    assert bytes(swa_arena) == _payload("zc:swa:a256:s0", 48)


def test_probe_matches_state_machine_and_degrades_on_fault() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(260, seed=61)

    assert store.probe(toks, block_shards=("s0",), swa_shards=("s0",)).mode is RecoveryMode.FULL_RECOMPUTE

    assert store.save(
        toks,
        block_pages=_build_block_pages(260, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok
    p_full = store.probe(toks, block_shards=("s0",), swa_shards=("s0",))
    assert p_full.mode is RecoveryMode.FULL_HIT
    assert p_full.hit_tokens == 256

    swa_be.clear()
    p_replay = store.probe(toks, block_shards=("s0",), swa_shards=("s0",))
    assert p_replay.mode is RecoveryMode.BOUNDED_REPLAY
    assert p_replay.replay_start == 128

    blk_be.set_unavailable()
    p_deg = store.probe(toks, block_shards=("s0",), swa_shards=("s0",))
    assert p_deg.mode is RecoveryMode.FULL_RECOMPUTE
    assert p_deg.degraded is True
    assert p_deg.degraded_pool == "block"


# ---------------------------------------------------------------------------
# 5. FakeStorageBackend：配额 LRU 淘汰、buffer 契约与故障注入
# ---------------------------------------------------------------------------


def test_fake_backend_lru_quota_eviction_and_recency_touch() -> None:
    be = FakeStorageBackend(capacity_bytes=200, name="quota-test")
    be.put("k1", memoryview(b"a" * 100))
    be.put("k2", memoryview(b"b" * 100))
    assert be.used_bytes == 200
    assert be.keys() == ("k1", "k2")

    # 读 k1 刷新其热度，使 k2 成为 LRU。
    buf = bytearray(100)
    assert be.get_into("k1", memoryview(buf)) is True
    assert bytes(buf) == b"a" * 100
    assert be.keys() == ("k2", "k1")

    # 写入 k3（100B）应淘汰 k2 而保留 k1。
    be.put("k3", memoryview(b"c" * 100))
    assert be.keys() == ("k1", "k3")
    assert be.used_bytes == 200
    assert be.eviction_count == 1
    assert be.stats().evicted_bytes == 100
    assert be.exists("k2") is False

    # 单个对象超过池总容量 → StorageQuotaError，且不淘汰现有对象。
    with pytest.raises(StorageQuotaError):
        be.put("too-big", memoryview(b"x" * 201))
    assert be.keys() == ("k1", "k3")
    assert be.used_bytes == 200


def test_fake_backend_buffer_isolation_and_contract_checks() -> None:
    be = FakeStorageBackend(name="buf-test")
    src = bytearray(b"12345678")
    be.put("k", memoryview(src))
    # 写完后篡改调用方 buffer 不应影响池内副本。
    src[:] = b"00000000"

    dst = bytearray(8)
    assert be.get_into("k", memoryview(dst)) is True
    assert bytes(dst) == b"12345678"
    dst[:] = b"ffffffff"
    dst2 = bytearray(8)
    assert be.get_into("k", memoryview(dst2)) is True
    assert bytes(dst2) == b"12345678"

    # 尺寸不符必须抛 StorageSizeMismatchError，而非返回 False。
    with pytest.raises(StorageSizeMismatchError) as exc_info:
        be.get_into("k", memoryview(bytearray(4)))
    assert exc_info.value.expected_bytes == 4
    assert exc_info.value.actual_bytes == 8

    # 非连续 buffer 与只读目标 buffer 必须拒绝。
    non_contig = memoryview(bytearray(16))[::2]
    with pytest.raises(ValueError, match="C-contiguous"):
        be.put("k2", non_contig)
    with pytest.raises(TypeError, match="writable"):
        be.get_into("k", memoryview(b"12345678"))


def test_dual_pool_independent_quota_eviction() -> None:
    # SWA 池只够放 1 个 64B checkpoint，block 池充裕 → 第二次写入淘汰第一次的 SWA，
    # 但第一次的 block 仍完整保留，触发 BOUNDED_REPLAY。
    store, blk_be, swa_be = _make_dual_store(block_capacity=4096, swa_capacity=64)
    blk_sizes = {"s0": 64}
    swa_sizes = {"s0": 64}

    req1 = _tokens(300, seed=71)
    req2 = _tokens(300, seed=72)
    assert store.save(req1, block_pages=_build_block_pages(300, blk_sizes, tag_prefix="r1"), swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="r1")).ok
    assert store.save(req2, block_pages=_build_block_pages(300, blk_sizes, tag_prefix="r2"), swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="r2")).ok

    assert swa_be.eviction_count == 1
    assert blk_be.eviction_count == 0

    plan1 = store.load(req1, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan1.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan1.hit_tokens == 256
    assert plan1.replay_start == 128

    plan2 = store.load(req2, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan2.mode is RecoveryMode.FULL_HIT
    assert plan2.hit_tokens == 256


# ---------------------------------------------------------------------------
# 6. 读写异常优雅降级（不抛未捕获异常）
# ---------------------------------------------------------------------------


def test_read_degrades_gracefully_on_block_or_swa_pool_errors(caplog: pytest.LogCaptureFixture) -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=81)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok

    # 场景 A：block 池宕机。
    blk_be.set_unavailable(TimeoutError("block master timeout"))
    with caplog.at_level(logging.WARNING):
        plan_blk_err = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_blk_err.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan_blk_err.degraded is True
    assert plan_blk_err.degraded_pool == "block"
    assert "block master timeout" in (plan_blk_err.degraded_error or "")
    assert plan_blk_err.block_payloads == {}
    assert plan_blk_err.swa_payloads == {}
    blk_be.set_available()

    # 场景 B：block page 0 命中但 page 1 抛错 → 整体优雅降级为 FULL_RECOMPUTE，不保留半截结果。
    p1_key = block_keys_for_tokens(store.namespace, toks, shards=("s0",))[1]["s0"]
    blk_be.inject_fault("get_into", RuntimeError("transport reset"), key=p1_key, remaining=1)
    plan_mid_err = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_mid_err.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan_mid_err.degraded is True
    assert plan_mid_err.degraded_pool == "block"
    assert plan_mid_err.block_payloads == {}

    # 场景 C：block 命中但 SWA 池抛异常（如超时/断连）→ 不伪装为普通 miss，降级为 FULL_RECOMPUTE。
    swa_be.set_unavailable(StorageUnavailableError("swa master down"))
    plan_swa_err = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_swa_err.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan_swa_err.degraded is True
    assert plan_swa_err.degraded_pool == "swa"
    assert plan_swa_err.hit_tokens == 0
    assert plan_swa_err.block_payloads == {}
    assert plan_swa_err.swa_payloads == {}
    swa_be.set_available()

    # 场景 D：对象字节数不符（StorageSizeMismatchError）→ 计入错误并优雅降级，不伪装为 miss。
    plan_size_err = store.load(toks, block_shard_sizes={"s0": 16}, swa_shard_sizes=swa_sizes)
    assert plan_size_err.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan_size_err.degraded is True
    assert plan_size_err.degraded_pool == "block"

    # 场景 E：恢复可用后重新命中。
    plan_ok = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_ok.mode is RecoveryMode.FULL_HIT
    assert not plan_ok.degraded

    metrics = store.metrics_snapshot()
    assert metrics.block_read_errors == 3
    assert metrics.swa_read_errors == 1
    assert metrics.degraded_reads == 4
    assert metrics.full_hits == 1
    assert metrics.load_calls == metrics.full_hits + metrics.bounded_replays + metrics.full_recomputes


def test_write_failures_and_backpressure_never_crash_inference() -> None:
    store, blk_be, swa_be = _make_dual_store(block_capacity=16, swa_capacity=48)
    toks = _tokens(300, seed=82)

    # block 对象 32B > 池容量 16B → 触发 StorageQuotaError 背压；SWA 池仍独立写成功。
    res = store.save(
        toks,
        block_pages=_build_block_pages(300, {"s0": 32}),
        swa_shards=_build_swa_shards(256, {"s0": 48}),
    )
    assert not res.ok
    assert res.degraded is True
    assert res.backpressure is True
    assert res.block_objects_written == 0
    assert len(res.block_errors) == 2
    assert res.swa_objects_written == 1
    assert len(res.swa_errors) == 0

    # 两池均宕机 → 仍返回 SaveResult，不抛异常。
    blk_be.set_unavailable()
    swa_be.set_unavailable()
    res_both = store.save(
        toks,
        block_pages=_build_block_pages(300, {"s0": 8}),
        swa_shards=_build_swa_shards(256, {"s0": 48}),
    )
    assert not res_both.ok
    assert len(res_both.block_errors) == 2
    assert len(res_both.swa_errors) == 1

    metrics = store.metrics_snapshot()
    assert metrics.block_write_errors == 4
    assert metrics.swa_write_errors == 1
    assert metrics.write_backpressure_events == 2


def test_toctou_eviction_between_probe_and_load() -> None:
    store, _, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=83)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok
    assert store.probe(toks, block_shards=("s0",), swa_shards=("s0",)).mode is RecoveryMode.FULL_HIT

    # 模拟探测后、正式 get_into 读取前 SWA 被淘汰。
    def evict_before_read(key: str) -> None:
        swa_be.delete(key)
        return None

    swa_be.inject_fault("get_into", evict_before_read, remaining=1)
    plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan.hit_tokens == 256
    assert plan.replay_start == 128
    assert not plan.degraded


# ---------------------------------------------------------------------------
# 7. 多线程并发安全测试
# ---------------------------------------------------------------------------


def test_concurrent_save_load_eviction_thread_safety() -> None:
    # 故意设置紧张容量，使多线程并发读写期间两池均持续发生 LRU 淘汰。
    store, blk_be, swa_be = _make_dual_store(block_capacity=384, swa_capacity=256)
    blk_sizes = {"s0": 32, "s1": 32}
    swa_sizes = {"s0": 48, "s1": 48}

    num_prefixes = 12
    sequences = [_tokens(300, seed=100 + i) for i in range(num_prefixes)]
    expected_blocks = [
        _build_block_pages(300, blk_sizes, tag_prefix=f"p{i}") for i in range(num_prefixes)
    ]
    expected_swas = [
        _build_swa_shards(256, swa_sizes, tag_prefix=f"p{i}") for i in range(num_prefixes)
    ]

    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for step in range(40):
                idx = (tid * 3 + step) % num_prefixes
                toks = sequences[idx]
                if step % 2 == 0:
                    res = store.save(
                        toks,
                        block_pages=expected_blocks[idx],
                        swa_shards=expected_swas[idx],
                    )
                    assert res.ok
                else:
                    plan = store.load(
                        toks,
                        block_shard_sizes=blk_sizes,
                        swa_shard_sizes=swa_sizes,
                    )
                    assert not plan.degraded
                    assert plan.overwrite_hit_blocks is False
                    if plan.mode is RecoveryMode.FULL_HIT:
                        assert plan.hit_tokens in (128, 256)
                        assert plan.swa_hit is True
                        assert plan.compute_start == plan.hit_tokens
                        assert plan.replay_tokens == 0
                        for p, shard_map in plan.block_payloads.items():
                            for s, view in shard_map.items():
                                assert bytes(view) == expected_blocks[idx][p][s]
                        for s, view in plan.swa_payloads.items():
                            assert bytes(view) == expected_swas[idx][s]
                    elif plan.mode is RecoveryMode.BOUNDED_REPLAY:
                        assert plan.hit_tokens in (128, 256)
                        assert plan.swa_hit is False
                        assert plan.replay_tokens == PAGE_SIZE
                        assert plan.compute_start == plan.hit_tokens - PAGE_SIZE
                        assert plan.swa_payloads == {}
                        for p, shard_map in plan.block_payloads.items():
                            for s, view in shard_map.items():
                                assert bytes(view) == expected_blocks[idx][p][s]
                    else:
                        assert plan.mode is RecoveryMode.FULL_RECOMPUTE
                        assert plan.hit_tokens == 0
                        assert plan.compute_start == 0
                        assert plan.block_payloads == {}
                        assert plan.swa_payloads == {}
        except BaseException as exc:  # pragma: no cover - 收集断言错误
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, tid) for tid in range(8)]
        for fut in futs:
            fut.result()

    assert errors == []
    assert blk_be.used_bytes <= 384
    assert swa_be.used_bytes <= 256
    assert blk_be.eviction_count > 0
    assert swa_be.eviction_count > 0

    metrics = store.metrics_snapshot()
    assert metrics.load_calls == 8 * 20
    assert metrics.save_calls == 8 * 20
    assert metrics.load_calls == metrics.full_hits + metrics.bounded_replays + metrics.full_recomputes
    assert metrics.degraded_reads == 0


# ---------------------------------------------------------------------------
# 8. PR #93 评审补齐：global_segment_size 校验 & block/SWA 并发探测与加载
# ---------------------------------------------------------------------------


def test_mooncake_pool_config_global_segment_size_validation() -> None:
    default_cfg = MooncakePoolConfig(master_address="127.0.0.1:50051")
    assert default_cfg.global_segment_size == 0

    for valid_size in (0, 1, 64 * 1024**2, 1024**3):
        cfg = MooncakePoolConfig(
            master_address="127.0.0.1:50051",
            global_segment_size=valid_size,
        )
        assert cfg.global_segment_size == valid_size

    for bad_size in (-1, -1024, True, False, "0", 1.5):
        with pytest.raises(ValueError, match="global_segment_size"):
            MooncakePoolConfig(
                master_address="127.0.0.1:50051",
                global_segment_size=bad_size,  # type: ignore[arg-type]
            )


def test_parallel_load_starts_swa_before_block_finishes() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 64}
    swa_sizes = {"s0": 80}
    toks = _tokens(300, seed=201)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes, tag_prefix="par"),
        swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="par"),
    ).ok

    # 场景 A（FULL_HIT）：Barrier(2) 强证 block 与 SWA 并发进入 get_into；
    # 若实现为串行等待 block 完成再查 SWA，barrier.wait 必然超时抛 BrokenBarrierError。
    barrier = threading.Barrier(2)
    events: list[str] = []
    ev_lock = threading.Lock()

    def block_hook(_key: str) -> None:
        with ev_lock:
            events.append("block_enter")
        barrier.wait(timeout=2.0)
        with ev_lock:
            events.append("block_after_barrier")
        return None

    def swa_hook(_key: str) -> None:
        with ev_lock:
            events.append("swa_enter")
        barrier.wait(timeout=2.0)
        with ev_lock:
            events.append("swa_after_barrier")
        return None

    blk_be.inject_fault("get_into", block_hook, remaining=1)
    swa_be.inject_fault("get_into", swa_hook, remaining=1)

    plan_hit = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_hit.mode is RecoveryMode.FULL_HIT
    assert plan_hit.hit_tokens == 256
    assert plan_hit.swa_hit is True
    assert bytes(plan_hit.block_payloads[0]["s0"]) == _payload("par:blk:p0:s0", 64)
    assert bytes(plan_hit.swa_payloads["s0"]) == _payload("par:swa:a256:s0", 80)
    # 双方均先进入 get_into 后才跨过屏障，证明 SWA 在 block 搬运结束前已启动。
    assert set(events[:2]) == {"block_enter", "swa_enter"}

    # 场景 B（SWA miss）：同样并发发起，SWA miss 后回退最后 128 token bounded replay。
    swa_be.clear()
    barrier_miss = threading.Barrier(2)
    blk_be.inject_fault("get_into", lambda _k: (barrier_miss.wait(timeout=2.0), None)[1], remaining=1)
    swa_be.inject_fault("get_into", lambda _k: (barrier_miss.wait(timeout=2.0), None)[1], remaining=1)
    plan_replay = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_replay.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan_replay.hit_tokens == 256
    assert plan_replay.replay_start == 128
    assert plan_replay.replay_end == 256
    assert plan_replay.replay_tokens == PAGE_SIZE
    assert plan_replay.overwrite_hit_blocks is False
    assert plan_replay.swa_payloads == {}

    # 场景 C（block miss + 并发预取命中 SWA）：并发启动，但最终门禁必须丢弃 SWA，禁止单独复用。
    assert store.save(toks, swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="par")).ok
    blk_be.clear()
    barrier_blk_miss = threading.Barrier(2)
    blk_be.inject_fault("get_into", lambda _k: (barrier_blk_miss.wait(timeout=2.0), None)[1], remaining=1)
    swa_be.inject_fault("get_into", lambda _k: (barrier_blk_miss.wait(timeout=2.0), None)[1], remaining=1)
    before_swa_hits = swa_be.stats().get_hits
    plan_blk_miss = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert swa_be.stats().get_hits == before_swa_hits + 1
    assert plan_blk_miss.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan_blk_miss.hit_tokens == 0
    assert plan_blk_miss.swa_hit is False
    assert plan_blk_miss.swa_payloads == {}
    assert plan_blk_miss.block_payloads == {}
    assert not plan_blk_miss.degraded


def test_parallel_probe_starts_swa_before_block_finishes() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=202)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok

    barrier = threading.Barrier(2)
    blk_be.inject_fault("exists", lambda _k: (barrier.wait(timeout=2.0), None)[1], remaining=1)
    swa_be.inject_fault("exists", lambda _k: (barrier.wait(timeout=2.0), None)[1], remaining=1)

    res = store.probe(toks, block_shards=("s0",), swa_shards=("s0",))
    assert res.mode is RecoveryMode.FULL_HIT
    assert res.hit_tokens == 256
    assert res.swa_hit is True

    # block 清空后并发 probe 仍须丢弃 SWA 命中。
    blk_be.clear()
    barrier2 = threading.Barrier(2)
    blk_be.inject_fault("exists", lambda _k: (barrier2.wait(timeout=2.0), None)[1], remaining=1)
    swa_be.inject_fault("exists", lambda _k: (barrier2.wait(timeout=2.0), None)[1], remaining=1)
    res_miss = store.probe(toks, block_shards=("s0",), swa_shards=("s0",))
    assert res_miss.mode is RecoveryMode.FULL_RECOMPUTE
    assert res_miss.hit_tokens == 0
    assert res_miss.swa_hit is False


def test_parallel_load_partial_block_hit_discards_speculative_swa_and_matches_boundary() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(520, seed=203)

    # 先写入 256 对齐的 block + SWA@256，再额外写入一个 512 对齐的 SWA@512（模拟候选锚点有残留但 block 只有前 2 页）。
    assert store.save(
        toks[:260],
        block_pages=_build_block_pages(260, blk_sizes, tag_prefix="p256"),
        swa_shards=_build_swa_shards(256, swa_sizes, tag_prefix="p256"),
    ).ok
    assert store.save(
        toks,
        block_pages={},
        swa_shards=_build_swa_shards(512, swa_sizes, tag_prefix="stale512"),
        swa_anchor=512,
    ).ok
    assert blk_be.object_count == 2
    assert swa_be.object_count == 2

    # 读 520 token：并发预取候选锚点 512，但 block 实际只命中 256 → 必须丢弃 SWA@512 并补查精确边界 SWA@256。
    plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan.mode is RecoveryMode.FULL_HIT
    assert plan.hit_tokens == 256
    assert plan.swa_checkpoint_anchor == 256
    assert bytes(plan.swa_payloads["s0"]) == _payload("p256:swa:a256:s0", 48)

    # 删除 SWA@256 后保留 SWA@512 → 不得错配 SWA@512，必须回退 128-token bounded replay [128, 256)。
    _, swa_keys_256 = swa_keys_for_tokens(store.namespace, toks[:260], shards=("s0",))
    assert swa_be.delete(swa_keys_256["s0"])
    plan_replay = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert plan_replay.mode is RecoveryMode.BOUNDED_REPLAY
    assert plan_replay.hit_tokens == 256
    assert plan_replay.replay_start == 128
    assert plan_replay.replay_end == 256
    assert plan_replay.swa_payloads == {}
    assert plan_replay.overwrite_hit_blocks is False


def test_parallel_load_discards_prefetched_swa_when_block_errors() -> None:
    store, blk_be, swa_be = _make_dual_store()
    blk_sizes = {"s0": 32}
    swa_sizes = {"s0": 48}
    toks = _tokens(300, seed=204)

    assert store.save(
        toks,
        block_pages=_build_block_pages(300, blk_sizes),
        swa_shards=_build_swa_shards(256, swa_sizes),
    ).ok

    barrier = threading.Barrier(2)

    def block_fail_after_barrier(_key: str) -> Exception:
        barrier.wait(timeout=2.0)
        return StorageUnavailableError("block pool down mid-flight")

    blk_be.inject_fault("get_into", block_fail_after_barrier, remaining=1)
    swa_be.inject_fault("get_into", lambda _k: (barrier.wait(timeout=2.0), None)[1], remaining=1)

    before_hits = swa_be.stats().get_hits
    plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
    assert swa_be.stats().get_hits == before_hits + 1
    assert plan.mode is RecoveryMode.FULL_RECOMPUTE
    assert plan.degraded is True
    assert plan.degraded_pool == "block"
    assert plan.hit_tokens == 0
    assert plan.swa_hit is False
    assert plan.swa_payloads == {}
    assert plan.block_payloads == {}


def test_dual_pool_store_custom_executor_lifecycle_and_validation() -> None:
    blk_be = FakeStorageBackend(name="block-exec")
    swa_be = FakeStorageBackend(name="swa-exec")
    ns = _make_namespace()

    with pytest.raises(TypeError, match="Executor"):
        DualPoolStore(
            block_store=blk_be,
            swa_store=swa_be,
            namespace=ns,
            executor="not-an-executor",  # type: ignore[arg-type]
        )

    with ThreadPoolExecutor(max_workers=2) as custom_exec:
        store = DualPoolStore(
            block_store=blk_be,
            swa_store=swa_be,
            namespace=ns,
            executor=custom_exec,
        )
        blk_sizes = {"s0": 32}
        swa_sizes = {"s0": 48}
        toks = _tokens(300, seed=205)
        assert store.save(
            toks,
            block_pages=_build_block_pages(300, blk_sizes),
            swa_shards=_build_swa_shards(256, swa_sizes),
        ).ok

        barrier = threading.Barrier(2)
        blk_be.inject_fault("get_into", lambda _k: (barrier.wait(timeout=2.0), None)[1], remaining=1)
        swa_be.inject_fault("get_into", lambda _k: (barrier.wait(timeout=2.0), None)[1], remaining=1)
        plan = store.load(toks, block_shard_sizes=blk_sizes, swa_shard_sizes=swa_sizes)
        assert plan.mode is RecoveryMode.FULL_HIT
        # 调用完成后不得关闭调用方注入的 executor。
        assert custom_exec.submit(lambda: 42).result(timeout=2.0) == 42
