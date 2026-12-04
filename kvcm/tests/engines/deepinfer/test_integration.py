"""DeepInfer Phase 1A + 1B + 1C 跨模块端到端联合离线单测。

验证 `store.py` (`DualPoolStore`)、`mooncake_backend.py` (`MooncakeStorageBackend` /
`DualMooncakeStorage`)、`staging.py` 与 `adapter.py` (`DeepInferKvAdapter`) 之间的
导出、配置衔接、异常层级与端到端联动读写/有界重放/单池故障降级。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

import kvcm.engines.deepinfer as deepinfer
from kvcm.backends.mooncake.client import (
    StoreClient,
    load_ascend_local_comm_res,
)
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

pytestmark = pytest.mark.smoke


def _load_module_from_path(mod_name: str, path: Path) -> Any:
    """按文件路径直接加载模块，避免 site-packages 中同名 `tests` 包遮蔽。"""
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module {mod_name!r} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_THIS_DIR = Path(__file__).resolve().parent
_TEST_ADAPTER_MOD = _load_module_from_path(
    "_deepinfer_integration_test_adapter", _THIS_DIR / "test_adapter.py"
)
_TEST_MOONCAKE_MOD = _load_module_from_path(
    "_deepinfer_integration_test_mooncake_backend", _THIS_DIR / "test_mooncake_backend.py"
)
FakeDeepInferEngine = _TEST_ADAPTER_MOD.FakeDeepInferEngine
FakeSyncEvent = _TEST_ADAPTER_MOD.FakeSyncEvent
FakeNativeStore = _TEST_MOONCAKE_MOD.FakeNativeStore
FakeStoreClient = _TEST_MOONCAKE_MOD.FakeStoreClient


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


# ---------------------------------------------------------------------------
# A5 真机兼容修复单测：NPU ACL context / ASCEND_LOCAL_COMM_RES / 遮蔽 tests 包
# ---------------------------------------------------------------------------


def _install_fake_mooncake_store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    events: list[tuple[str, Any]],
) -> None:
    class _FakeDistributedStore:
        def setup(self, *args: Any) -> int:
            events.append(("setup", (args, os.environ.get("ASCEND_LOCAL_COMM_RES"))))
            return 0

        def close(self) -> None:
            events.append(("close", None))

    mc_pkg = types.ModuleType("mooncake")
    mc_store = types.ModuleType("mooncake.store")
    mc_store.MooncakeDistributedStore = _FakeDistributedStore  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", mc_pkg)
    monkeypatch.setitem(sys.modules, "mooncake.store", mc_store)


def _install_fake_torch_npu(
    monkeypatch: pytest.MonkeyPatch,
    *,
    available: bool,
    events: list[tuple[str, Any]],
) -> None:
    class _FakeNpu:
        @staticmethod
        def is_available() -> bool:
            events.append(("is_available", available))
            return available

        @staticmethod
        def set_device(dev: int) -> None:
            events.append(("set_device", dev))

    torch_mod = types.ModuleType("torch")
    torch_mod.npu = _FakeNpu()  # type: ignore[attr-defined]
    torch_npu_mod = types.ModuleType("torch_npu")
    monkeypatch.setitem(sys.modules, "torch", torch_mod)
    monkeypatch.setitem(sys.modules, "torch_npu", torch_npu_mod)


def test_store_client_tcp_best_effort_sets_npu_device_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """protocol='tcp' 时若 torch+torch_npu 存在且 NPU 可用，须在 setup 前调用 set_device。"""
    events: list[tuple[str, Any]] = []
    _install_fake_mooncake_store(monkeypatch, events=events)
    _install_fake_torch_npu(monkeypatch, available=True, events=events)

    client = StoreClient()
    client.connect(
        local_hostname="10.0.0.10:18111",
        master_server_address="10.0.0.10:50151",
        protocol="tcp",
        ascend_device=2,
    )
    client.close()

    event_names = [name for name, _ in events]
    assert event_names == ["is_available", "set_device", "setup", "close"]
    assert events[1] == ("set_device", 2)


def test_store_client_tcp_skips_set_device_when_npu_unavailable_or_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """protocol='tcp' 时 NPU 不可用或未装 torch/torch_npu 均应静默跳过并正常连接。"""
    # 场景 1：torch+torch_npu 存在但 is_available() 为 False
    events_unavail: list[tuple[str, Any]] = []
    _install_fake_mooncake_store(monkeypatch, events=events_unavail)
    _install_fake_torch_npu(monkeypatch, available=False, events=events_unavail)

    c1 = StoreClient()
    c1.connect(
        local_hostname="10.0.0.10:18111",
        master_server_address="10.0.0.10:50151",
        protocol="tcp",
        ascend_device=1,
    )
    c1.close()
    assert [name for name, _ in events_unavail] == ["is_available", "setup", "close"]

    # 场景 2：torch_npu 不可导入（模拟无 NPU 宿主机）
    events_no_npu: list[tuple[str, Any]] = []
    _install_fake_mooncake_store(monkeypatch, events=events_no_npu)
    monkeypatch.setitem(sys.modules, "torch_npu", None)  # 触发 ImportError

    c2 = StoreClient()
    c2.connect(
        local_hostname="10.0.0.10:18111",
        master_server_address="10.0.0.10:50151",
        protocol="tcp",
        ascend_device=0,
    )
    c2.close()
    assert [name for name, _ in events_no_npu] == ["setup", "close"]


def test_store_client_ascend_loads_local_comm_res_when_unset_and_preserves_existing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """protocol='ascend' 未设 ASCEND_LOCAL_COMM_RES 时从目录读取，已设时不覆盖，缺文件不报错。"""
    ep3 = '{"version":"1.3","device":3}'
    (tmp_path / "ub_endpoint_npu_3.json").write_text(f"  {ep3}\n", encoding="utf-8")
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES_PATH", str(tmp_path))

    # 1. 未设置 ASCEND_LOCAL_COMM_RES → 自动读取 ub_endpoint_npu_3.json
    monkeypatch.delenv("ASCEND_LOCAL_COMM_RES", raising=False)
    events: list[tuple[str, Any]] = []
    _install_fake_mooncake_store(monkeypatch, events=events)
    _install_fake_torch_npu(monkeypatch, available=True, events=events)

    c1 = StoreClient()
    c1.connect(
        local_hostname="10.0.0.10:18111",
        master_server_address="10.0.0.10:50151",
        protocol="ascend",
        ascend_device=3,
    )
    c1.close()
    assert os.environ.get("ASCEND_LOCAL_COMM_RES") == ep3
    setup_events = [val for name, val in events if name == "setup"]
    assert setup_events[0][1] == ep3
    assert ("set_device", 3) in events

    # 2. 已设置 ASCEND_LOCAL_COMM_RES → 保持原值不被覆写
    custom = '{"version":"1.3","custom":true}'
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES", custom)
    events2: list[tuple[str, Any]] = []
    _install_fake_mooncake_store(monkeypatch, events=events2)
    _install_fake_torch_npu(monkeypatch, available=True, events=events2)

    c2 = StoreClient()
    c2.connect(
        local_hostname="10.0.0.10:18112",
        master_server_address="10.0.0.10:50151",
        protocol="ascend",
        ascend_device=3,
    )
    c2.close()
    assert os.environ.get("ASCEND_LOCAL_COMM_RES") == custom

    # 3. 对应卡号 JSON 不存在 → best-effort 静默跳过，不报错
    monkeypatch.delenv("ASCEND_LOCAL_COMM_RES", raising=False)
    assert load_ascend_local_comm_res(7) is None
    assert "ASCEND_LOCAL_COMM_RES" not in os.environ


def test_store_segment_holder_overrides_inherited_ascend_local_comm_res(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """store_segment_holder 按本进程 --ascend-device 覆写继承自其他卡的 ASCEND_LOCAL_COMM_RES。"""
    holder_path = (
        Path(__file__).resolve().parents[3]
        / "kvcm"
        / "engines"
        / "deepinfer"
        / "scripts"
        / "store_segment_holder.py"
    )
    holder_mod = _load_module_from_path("_deepinfer_test_store_segment_holder", holder_path)

    ep0 = '{"version":"1.3","device":0}'
    ep5 = '{"version":"1.3","device":5}'
    (tmp_path / "ub_endpoint_npu_0.json").write_text(ep0, encoding="utf-8")
    (tmp_path / "ub_endpoint_npu_5.json").write_text(ep5, encoding="utf-8")
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES_PATH", str(tmp_path))
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES", ep0)
    monkeypatch.delenv("ASCEND_RT_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("ASCEND_BASE_PORT", raising=False)
    monkeypatch.delenv("HCCL_NPU_SOCKET_PORT_RANGE", raising=False)

    # protocol=tcp 不修改环境变量
    assert (
        holder_mod._configure_ascend_env(
            protocol="tcp",
            ascend_device="5",
            ascend_base_port="23200",
            hccl_port_range="26200-26234",
        )
        == 0
    )
    assert os.environ.get("ASCEND_LOCAL_COMM_RES") == ep0
    assert "ASCEND_RT_VISIBLE_DEVICES" not in os.environ

    # protocol=ascend + --ascend-device 5 → 覆写为卡 5 的 JSON
    logical_dev = holder_mod._configure_ascend_env(
        protocol="ascend",
        ascend_device="5",
        ascend_base_port="23200",
        hccl_port_range="26200-26234",
    )
    assert logical_dev == 0
    assert os.environ.get("ASCEND_RT_VISIBLE_DEVICES") == "5"
    assert os.environ.get("ASCEND_BASE_PORT") == "23200"
    assert os.environ.get("HCCL_NPU_SOCKET_PORT_RANGE") == "26200-26234"
    assert os.environ.get("ASCEND_LOCAL_COMM_RES") == ep5


def test_integration_module_loads_when_site_packages_shadows_tests_package(
    tmp_path: Path,
) -> None:
    """即使 site-packages 中存在顶层 tests/__init__.py 遮蔽，本测试模块仍可独立导入。"""
    shadow_dir = tmp_path / "shadow_site_packages"
    (shadow_dir / "tests").mkdir(parents=True)
    (shadow_dir / "tests" / "__init__.py").write_text("# shadowing tests pkg\n", encoding="utf-8")

    kvcm_root = Path(__file__).resolve().parents[3]
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [str(shadow_dir), str(kvcm_root)]
    if existing_pp:
        pp_parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    code = (
        "import importlib.util, tests; "
        f"assert tests.__file__.startswith({str(shadow_dir)!r}); "
        f"spec = importlib.util.spec_from_file_location('ti', {str(Path(__file__).resolve())!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert hasattr(mod, 'FakeDeepInferEngine') and hasattr(mod, 'FakeStoreClient')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
