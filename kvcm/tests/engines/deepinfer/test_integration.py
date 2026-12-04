"""DeepInfer Phase 1A + 1B + 1C 跨模块端到端联合离线单测。

验证 `store.py` (`DualPoolStore`)、`mooncake_backend.py` (`MooncakeStorageBackend` /
`DualMooncakeStorage`)、`staging.py` 与 `adapter.py` (`DeepInferKvAdapter`) 之间的
导出、配置衔接、异常层级与端到端联动读写/有界重放/单池故障降级。
"""

from __future__ import annotations

import subprocess
import sys

import pytest

import kvcm.engines.deepinfer as deepinfer
from kvcm.engines.deepinfer import (
    STORAGE_MEDIA_DRAM,
    STORAGE_MEDIA_NOF_SSD,
    AdapterConfig,
    BlockPageLayout,
    DeepInferConfig,
    DeepInferKvAdapter,
    DualMooncakeConfig,
    DualMooncakeStorage,
    DualPoolStore,
    KeyNamespace,
    MooncakeClientOptions,
    MooncakeErrorCode,
    MooncakePoolConfig,
    MooncakePoolFullError,
    MooncakeStorageBackend,
    MooncakeStorageError,
    MooncakeTimeoutError,
    RecoveryMode,
    StorageError,
    StorageQuotaError,
    StorageUnavailableError,
    SwaStateLayout,
    attach_to_llm_engine,
    compute_layout_id,
    serialize_swa_state_to_staging,
)
from kvcm.engines.deepinfer import adapter as adapter_mod
from kvcm.engines.deepinfer import store as store_mod
from tests.engines.deepinfer.test_adapter import FakeDeepInferEngine, FakeSyncEvent
from tests.engines.deepinfer.test_mooncake_backend import FakeNativeStore, FakeStoreClient

pytestmark = pytest.mark.smoke


def test_package_exports_isolation_and_unified_types() -> None:
    """顶层包导出完整、不触发原生扩展导入，且跨模块共享同一 RecoveryMode 与异常基类。"""
    for sym in (
        "DualPoolStore",
        "MooncakeStorageBackend",
        "DualMooncakeStorage",
        "DualMooncakeConfig",
        "MooncakeClientOptions",
        "DeepInferKvAdapter",
        "AdapterConfig",
        "BlockPageLayout",
        "SwaStateLayout",
        "RecoveryMode",
        "STORAGE_MEDIA_DRAM",
        "STORAGE_MEDIA_NOF_SSD",
    ):
        assert hasattr(deepinfer, sym), f"missing export {sym}"

    # 在独立子进程中验证顶层导入不拉起 mooncake / kvcm.backends.mooncake / torch。
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, kvcm.engines.deepinfer as m; "
                "assert 'mooncake' not in sys.modules; "
                "assert 'kvcm.backends.mooncake' not in sys.modules; "
                "assert 'torch' not in sys.modules"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0

    assert store_mod.RecoveryMode is adapter_mod.RecoveryMode is RecoveryMode
    assert issubclass(MooncakeStorageError, StorageError)
    assert issubclass(MooncakePoolFullError, StorageQuotaError)
    assert issubclass(MooncakeTimeoutError, StorageUnavailableError)


def test_pool_config_global_segment_size_bridges_to_mooncake_backend() -> None:
    """MooncakePoolConfig.global_segment_size 能正确透传至 MooncakeStorageBackend。"""
    blk_native = FakeNativeStore()
    swa_native = FakeNativeStore()
    blk_clients: list[FakeStoreClient] = []
    swa_clients: list[FakeStoreClient] = []

    def _make_blk() -> FakeStoreClient:
        c = FakeStoreClient(blk_native)
        blk_clients.append(c)
        return c

    def _make_swa() -> FakeStoreClient:
        c = FakeStoreClient(swa_native)
        swa_clients.append(c)
        return c

    pools = DeepInferConfig(
        block=MooncakePoolConfig(
            master_address="10.0.0.10:50151",
            segment_bytes=1024**3,
            global_segment_size=64 * 1024 * 1024,
        ),
        swa=MooncakePoolConfig(
            master_address="10.0.0.10:50251",
            segment_bytes=1024**3,
            global_segment_size=16 * 1024 * 1024,
        ),
    )

    dual = DualMooncakeStorage.from_deepinfer_config(
        pools,
        block_client_factory=_make_blk,
        swa_client_factory=_make_swa,
    )
    dual.connect_all()
    try:
        assert blk_clients[0].connect_calls[0]["global_segment_size"] == 64 * 1024 * 1024
        assert swa_clients[0].connect_calls[0]["global_segment_size"] == 16 * 1024 * 1024
        assert dual.block.stats().global_segment_size == 64 * 1024 * 1024
        assert dual.swa.stats().global_segment_size == 16 * 1024 * 1024
    finally:
        dual.close_all()

    # 若 pool_config 与 options 同时显式设置不同的非零 global_segment_size，应立即报错。
    with pytest.raises(ValueError, match="conflicting global_segment_size"):
        MooncakeStorageBackend(
            pools.block,
            MooncakeClientOptions(pool_name="block", global_segment_size=128 * 1024 * 1024),
        )


def test_dual_pool_store_end_to_end_with_mooncake_backend() -> None:
    """DualPoolStore + MooncakeStorageBackend(fake client)：全命中、有界重放与池满背压。"""
    blk_native = FakeNativeStore()
    swa_native = FakeNativeStore()

    pools = DeepInferConfig(
        block=MooncakePoolConfig(master_address="10.0.0.10:50151"),
        swa=MooncakePoolConfig(master_address="10.0.0.10:50251"),
    )
    dual = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname="10.0.0.10:18111",
                protocol="tcp",
                storage_media=STORAGE_MEDIA_DRAM,
                global_segment_size=0,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname="10.0.0.10:18211",
                protocol="tcp",
                storage_media=STORAGE_MEDIA_DRAM,
                global_segment_size=0,
            ),
        ),
        block_client_factory=lambda: FakeStoreClient(blk_native),
        swa_client_factory=lambda: FakeStoreClient(swa_native),
    )
    dual.connect_all()
    try:
        ns = KeyNamespace(
            model_revision="deepseek-v4.1-flash@a5",
            layout_id=compute_layout_id(layout_version="native-v1", dtype="fp4_mxfp8"),
        )
        store = DualPoolStore(
            block_store=dual.block,
            swa_store=dual.swa,
            namespace=ns,
        )

        # 1. 保存 513 tokens（4 个完整 block 页，SWA checkpoint 锚点 512）
        tokens = list(range(1000, 1513))
        block_pages = {p: {"s0": bytes([(p + 1) & 0xFF]) * 256} for p in range(4)}
        swa_payload = {"s0": bytes([0x5A]) * 128}

        save_res = store.save(tokens, block_pages=block_pages, swa_shards=swa_payload)
        assert save_res.ok
        assert save_res.block_objects_written == 4
        assert save_res.swa_checkpoint_anchor == 512
        assert save_res.swa_objects_written == 1

        # 2. 再次加载应走 FULL_HIT（且与统一 RecoveryMode 恒等）
        plan_hit = store.load(
            tokens,
            block_shard_sizes={"s0": 256},
            swa_shard_sizes={"s0": 128},
        )
        assert plan_hit.mode is RecoveryMode.FULL_HIT
        assert plan_hit.hit_tokens == 512
        assert plan_hit.compute_start == 512
        assert bytes(plan_hit.swa_payloads["s0"]) == swa_payload["s0"]

        # 3. 仅清空 SWA 池 → BOUNDED_REPLAY（保留已命中 block，回放 [384, 512)）
        swa_native._data.clear()
        plan_replay = store.load(
            tokens,
            block_shard_sizes={"s0": 256},
            swa_shard_sizes={"s0": 128},
        )
        assert plan_replay.mode is RecoveryMode.BOUNDED_REPLAY
        assert plan_replay.hit_tokens == 512
        assert plan_replay.replay_start == 384
        assert plan_replay.replay_end == 512
        assert plan_replay.overwrite_hit_blocks is False

        # 4. 注入 Mooncake NO_AVAILABLE_HANDLE (-200) → DualPoolStore 识别为背压信号
        blk_native.put_rc_override = int(MooncakeErrorCode.NO_AVAILABLE_HANDLE)
        tokens_bp = list(range(5000, 5257))
        bp_res = store.save(
            tokens_bp,
            block_pages={0: {"s0": b"x" * 256}},
            swa_shards={"s0": b"y" * 128},
        )
        assert bp_res.degraded
        assert bp_res.backpressure is True
        assert store.metrics_snapshot().write_backpressure_events == 1
        # SWA 池仍独立写入成功
        assert bp_res.swa_objects_written == 1
    finally:
        assert all(dual.close_all().values())


def test_adapter_end_to_end_with_mooncake_backend_and_fault_isolation() -> None:
    """DeepInferKvAdapter + DualMooncakeStorage(fake client)：Prefill/Replay/SWA 故障隔离。"""
    blk_native = FakeNativeStore()
    swa_native = FakeNativeStore()

    pools = DeepInferConfig(
        block=MooncakePoolConfig(master_address="10.0.0.10:50151"),
        swa=MooncakePoolConfig(master_address="10.0.0.10:50251"),
    )
    dual = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname="10.0.0.10:18111",
                protocol="tcp",
                storage_media=STORAGE_MEDIA_DRAM,
                global_segment_size=32 * 1024 * 1024,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname="10.0.0.10:18211",
                protocol="tcp",
                storage_media=STORAGE_MEDIA_DRAM,
                global_segment_size=0,
            ),
        ),
        block_client_factory=lambda: FakeStoreClient(blk_native),
        swa_client_factory=lambda: FakeStoreClient(swa_native),
    )
    dual.connect_all()
    try:
        block_layout = BlockPageLayout(
            layout_id="native-blk-v1",
            bytes_per_block=512,
            shards=("s0",),
        )
        swa_layout = SwaStateLayout(
            layout_id="native-swa-v1",
            swa_store_num_layer=2,
            swa_block_size_inference=128,
            swa_block_size_kvstore=128,
            swa_bytes_per_token=4,
            shards=("s0",),
        )
        adapter_cfg = AdapterConfig(
            model_revision="deepseek-v4.1-flash@a5",
            block_layout=block_layout,
            swa_layout=swa_layout,
            scope="shared-a5",
        )
        adapter = DeepInferKvAdapter(
            config=adapter_cfg,
            block_store=dual.block,
            swa_store=dual.swa,
        )

        engine = FakeDeepInferEngine(
            block_layout=block_layout,
            swa_layout=swa_layout,
            num_blocks=64,
            num_states=16,
        )
        attach_to_llm_engine(engine, adapter)

        shared_prefix = list(range(2000, 2384))  # 384 tokens -> 3 full pages
        prompt_a = shared_prefix + list(range(9000, 9016))  # L = 400 -> C = 384
        prompt_b = shared_prefix + list(range(9500, 9520))  # L = 404

        # 1. 首次请求冷启动 → Prefill 执行并保存到 Mooncake 双池
        seq1, res1 = adapter.add_request_with_kv_cache(
            engine,
            user_id="u1",
            request_id="req-1",
            sampling_params={},
            prompt_token_ids=prompt_a,
        )
        assert seq1 is not None and res1 is not None
        assert res1.mode is RecoveryMode.FULL_RECOMPUTE

        traces1 = engine.run_prefill(seq1, adapter, write_tag="cold-a5")
        assert traces1[0]["write_summary"].block_pages_saved == 3
        assert traces1[0]["write_summary"].swa_checkpoints_saved == 1
        assert len(blk_native._data) == 3
        assert len(swa_native._data) == 1

        saved_blocks = [
            engine._blocks_by_shard["s0"].row_bytes(seq1.block_table[p]) for p in range(3)
        ]
        saved_swa = bytearray(swa_layout.state_size_to_disk)
        serialize_swa_state_to_staging(
            engine._states_by_shard["s0"],
            seq1.state_id,
            384,
            swa_layout,
            memoryview(saved_swa),
        )

        # 2. 跨用户同前缀请求 → FULL_HIT 且 HBM 字节完全还原
        seq2, res2 = adapter.add_request_with_kv_cache(
            engine,
            user_id="u2",
            request_id="req-2",
            sampling_params={},
            prompt_token_ids=prompt_b,
            h2d_event=FakeSyncEvent(),
        )
        assert seq2 is not None and res2 is not None
        assert res2.mode is RecoveryMode.FULL_HIT
        assert res2.block_hit_tokens == 384
        assert seq2.num_cached_tokens == 384
        assert seq2.cached_hit_tokens == 384
        for p in range(3):
            assert engine._blocks_by_shard["s0"].row_bytes(seq2.block_table[p]) == saved_blocks[p]
        loaded_swa = bytearray(swa_layout.state_size_to_disk)
        serialize_swa_state_to_staging(
            engine._states_by_shard["s0"],
            seq2.state_id,
            384,
            swa_layout,
            memoryview(loaded_swa),
        )
        assert bytes(loaded_swa) == bytes(saved_swa)

        # 3. SWA Master 宕机：block 池仍正常命中，adapter 降级为 BOUNDED_REPLAY 且屏蔽已命中 block 写槽
        swa_native.alive = False
        seq3, res3 = adapter.add_request_with_kv_cache(
            engine,
            user_id="u3",
            request_id="req-3",
            sampling_params={},
            prompt_token_ids=prompt_b,
            h2d_event=FakeSyncEvent(),
        )
        assert seq3 is not None and res3 is not None
        assert res3.mode is RecoveryMode.BOUNDED_REPLAY
        assert res3.block_hit_tokens == 384
        assert res3.num_cached_tokens == 256
        assert res3.cached_hit_tokens == 384
        assert seq3.swa_valid_start == 256
        assert res3.replay_plan is not None
        assert res3.replay_plan.replay_start == 256

        prompt_inputs = {
            "positions_c": {"1": [256, 300, 383, 384]},
            "slot_mapping_store_ca": {"1": [10, 11, 12, 13]},
            "cu_compressed_seqlens_q": {"1": [0, 4]},
        }
        masked = adapter.apply_replay_write_mask(prompt_inputs, [seq3])
        assert masked == 3
        assert prompt_inputs["slot_mapping_store_ca"]["1"] == [-1, -1, -1, 13]

        # 4. SWA Master 恢复并重连后再次命中 FULL_HIT
        swa_native.alive = True
        dual.swa.reconnect()
        seq4, res4 = adapter.add_request_with_kv_cache(
            engine,
            user_id="u4",
            request_id="req-4",
            sampling_params={},
            prompt_token_ids=prompt_b,
        )
        assert seq4 is not None and res4 is not None
        assert res4.mode is RecoveryMode.FULL_HIT
    finally:
        assert adapter.close() == (0, 0)
        assert all(dual.close_all().values())
