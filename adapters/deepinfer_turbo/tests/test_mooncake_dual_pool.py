# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for DualPoolMooncakeBackend and MooncakePoolClient."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from deepinfer_turbo.kv_cache.transfer.backends.mooncake_dual_pool import (
    DEFAULT_BLOCK_MASTER,
    DEFAULT_SWA_MASTER,
    KV_POOL_TENANTS,
    SMALL_16G_PRESET,
    WORKER_GLOBAL_SEGMENT_SIZE,
    DualPoolConfig,
    DualPoolMooncakeBackend,
    MooncakeErrorCode,
    MooncakePoolClient,
    MooncakeTenantConfig,
    ensure_npu_acl_context,
    is_swa_key,
    load_ascend_local_comm_res,
    preload_openssl_globally,
)

from .conftest import FakeMooncakeStore

pytestmark = pytest.mark.cpu


def test_small_16g_preset_and_config_validation() -> None:
    cfg = DualPoolConfig.small_16g(host="127.0.0.1", protocol="tcp")
    assert KV_POOL_TENANTS == ("block", "swa")
    assert cfg.block.master_server_address == DEFAULT_BLOCK_MASTER
    assert cfg.swa.master_server_address == DEFAULT_SWA_MASTER
    assert cfg.block.global_segment_size == WORKER_GLOBAL_SEGMENT_SIZE == 0
    assert cfg.swa.global_segment_size == WORKER_GLOBAL_SEGMENT_SIZE == 0
    assert SMALL_16G_PRESET["block"]["segment_bytes"] == 16 << 30
    assert SMALL_16G_PRESET["swa"]["segment_bytes"] == 2 << 30

    # Must reject identical master endpoints by default for eviction isolation.
    with pytest.raises(ValueError, match="distinct mooncake_master endpoints"):
        DualPoolConfig(
            block=MooncakeTenantConfig(tenant="block", master_server_address="127.0.0.1:50151"),
            swa=MooncakeTenantConfig(tenant="swa", master_server_address="127.0.0.1:50151"),
        )


def test_from_moriio_config_dict_and_object() -> None:
    raw = {
        "kv_connector": "MooncakeStoreConnector",
        "kv_pool": {
            "enabled": True,
            "protocol": "tcp",
            "staging_mb": 128,
            "sync_write": True,
            "store": {
                "block": {"master_server_address": "127.0.0.1:51151"},
                "swa": {"master_server_address": "127.0.0.1:51251"},
            },
        },
    }
    cfg = DualPoolConfig.from_moriio_config(raw)
    assert cfg.connector == "MooncakeStoreConnector"
    assert cfg.staging_mb == 128
    assert cfg.sync_write is True
    assert cfg.block.master_server_address == "127.0.0.1:51151"
    assert cfg.swa.master_server_address == "127.0.0.1:51251"

    moriio_obj = types.SimpleNamespace(
        kv_connector="MooncakeStoreConnector",
        kv_pool_enabled=True,
        store={
            "block": {"master_server_address": "127.0.0.1:52151"},
            "swa": {"master_server_address": "127.0.0.1:52251"},
        },
    )
    cfg2 = DualPoolConfig.from_moriio_config(moriio_obj)
    assert cfg2.block.master_server_address == "127.0.0.1:52151"
    assert cfg2.swa.master_server_address == "127.0.0.1:52251"


def test_dual_tenant_isolation_and_eviction_independence(
    fake_store_pair: tuple[FakeMooncakeStore, FakeMooncakeStore],
) -> None:
    blk_store, swa_store = fake_store_pair
    cfg = DualPoolConfig.small_16g()
    with DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk_store,
        swa_store_factory=lambda: swa_store,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    ) as backend:
        assert backend.ready
        assert blk_store.setup_calls[0][2] == 0  # pure-client global_segment_size=0
        assert swa_store.setup_calls[0][2] == 0

        kv_k0 = "di_v41:kv:fp01:0:aaaa"
        kv_k1 = "di_v41:kv:fp01:1:bbbb"
        st_k1 = "di_v41:st:fp01:1:bbbb"
        assert not is_swa_key(kv_k0)
        assert is_swa_key(st_k1)
        assert is_swa_key("legacy.st")

        rc = backend.put_batch([kv_k0, st_k1, kv_k1], [b"blk0", b"swa1", b"blk1"])
        assert rc == 0
        assert set(blk_store.data.keys()) == {kv_k0, kv_k1}
        assert set(swa_store.data.keys()) == {st_k1}

        assert backend.batch_is_exist([kv_k0, st_k1, kv_k1, "di_v41:kv:fp01:2:miss"]) == [1, 1, 1, 0]

        # Simulate full eviction on the block master; SWA master must remain untouched.
        blk_store.evict_all()
        assert backend.batch_is_exist([kv_k0, st_k1, kv_k1]) == [0, 1, 0]
        assert swa_store.data[st_k1] == b"swa1"

        st = backend.stats()
        assert st["block"]["put_keys"] == 2
        assert st["swa"]["put_keys"] == 1


def test_put_batch_and_batch_is_exist_normalization() -> None:
    blk_list_ok = FakeMooncakeStore(put_batch_style="list")
    swa_list_err = FakeMooncakeStore(
        put_batch_style="list",
        put_rc=int(MooncakeErrorCode.NO_AVAILABLE_HANDLE),
    )
    cfg = DualPoolConfig.small_16g()
    backend = DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk_list_ok,
        swa_store_factory=lambda: swa_list_err,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    )
    backend.connect()
    try:
        assert backend.block_client.put_batch(["di_v41:kv:f:0:a", "di_v41:kv:f:1:b"], [b"1", b"2"]) == 0
        rc = backend.put_batch(["di_v41:kv:f:0:a", "di_v41:st:f:0:a"], [b"1", b"2"])
        assert isinstance(rc, int)
        assert rc == int(MooncakeErrorCode.NO_AVAILABLE_HANDLE)

        # Negative rc values from batch_is_exist must normalize strictly to 0.
        blk_list_ok.exists_override = [1, -900, -704, 0, True, False]
        assert backend.exists_blocks(["k0", "k1", "k2", "k3", "k4", "k5"]) == [1, 0, 0, 0, 1, 0]
    finally:
        backend.close()


def test_register_buffer_two_phase_rollback() -> None:
    # Case 1: SWA returns non-zero error code -> block registration rolled back.
    blk_store = FakeMooncakeStore()
    swa_store = FakeMooncakeStore(register_rc=-12)
    cfg = DualPoolConfig.small_16g()
    backend = DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk_store,
        swa_store_factory=lambda: swa_store,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    )
    backend.connect()
    try:
        ptr = 2 << 20
        assert backend.register_buffer(ptr, 4 << 20) is False
        assert ptr not in blk_store.registered
        assert ptr in blk_store.unregistered
    finally:
        backend.close()

    # Case 2: SWA raises exception -> block registration rolled back and exception propagated.
    blk_store2 = FakeMooncakeStore()
    swa_store2 = FakeMooncakeStore(register_raises=RuntimeError("hixl mr error"))
    backend2 = DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk_store2,
        swa_store_factory=lambda: swa_store2,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    )
    backend2.connect()
    try:
        ptr = 4 << 20
        with pytest.raises(RuntimeError, match="hixl mr error"):
            backend2.register_buffer(ptr, 4 << 20)
        assert ptr not in blk_store2.registered
        assert ptr in blk_store2.unregistered
    finally:
        backend2.close()


def test_connect_rollback_when_swa_fails() -> None:
    blk_store = FakeMooncakeStore(setup_rc=0)
    swa_store = FakeMooncakeStore(setup_rc=-600)
    cfg = DualPoolConfig.small_16g()
    backend = DualPoolMooncakeBackend(
        cfg,
        block_store_factory=lambda: blk_store,
        swa_store_factory=lambda: swa_store,
        acl_init_fn=lambda p, d: False,
        openssl_preload_fn=lambda: [],
    )
    with pytest.raises(RuntimeError, match="rc=-600"):
        backend.connect()
    assert blk_store.closed is True
    assert not backend.ready


def test_runtime_guards_openssl_acl_and_comm_res(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Missing paths are silently ignored without raising.
    assert preload_openssl_globally(["/nonexistent/libcrypto.so.3"]) == []

    # Mock torch + torch_npu to verify ensure_npu_acl_context calls set_device.
    set_devices: list[int] = []
    fake_npu = types.SimpleNamespace(
        is_available=lambda: True,
        set_device=lambda dev: set_devices.append(dev),
    )
    fake_torch = types.ModuleType("torch")
    fake_torch.npu = fake_npu  # type: ignore[attr-defined]
    fake_torch_npu = types.ModuleType("torch_npu")
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torch_npu", fake_torch_npu)

    assert ensure_npu_acl_context("tcp", ascend_device=3) is True
    assert ensure_npu_acl_context("ascend", ascend_device=5) is True
    assert set_devices == [3, 5]

    # load_ascend_local_comm_res loads JSON from directory into env.
    monkeypatch.delenv("ASCEND_LOCAL_COMM_RES", raising=False)
    ep_file = tmp_path / "ub_endpoint_npu_2.json"
    ep_file.write_text('{"device": 2}', encoding="utf-8")
    loaded = load_ascend_local_comm_res(2, comm_res_dir=tmp_path)
    assert loaded == '{"device": 2}'
    assert MooncakePoolClient(MooncakeTenantConfig(tenant="block", master_server_address="127.0.0.1:50151")).tenant == "block"


def test_connect_lazy_acl_init_for_tcp_and_eager_for_ascend() -> None:
    # 1. protocol="tcp" with rc=0 must NOT invoke acl_init_fn eagerly.
    acl_calls: list[tuple[str, int]] = []
    tcp_store = FakeMooncakeStore(setup_rc=0)
    tcp_client = MooncakePoolClient(
        MooncakeTenantConfig(tenant="block", master_server_address="127.0.0.1:50151", protocol="tcp"),
        store_factory=lambda: tcp_store,
        acl_init_fn=lambda proto, dev: (acl_calls.append((proto, dev)), True)[1],
        openssl_preload_fn=lambda: [],
    )
    tcp_client.connect()
    try:
        assert acl_calls == []
        assert len(tcp_store.setup_calls) == 1
    finally:
        tcp_client.close()

    # 2. protocol="tcp" hitting legacy rc=-600 lazily invokes acl_init_fn and retries once.
    acl_retry_calls: list[tuple[str, int]] = []
    attempts = [FakeMooncakeStore(setup_rc=int(MooncakeErrorCode.INVALID_PARAMS)), FakeMooncakeStore(setup_rc=0)]
    attempt_idx = {"n": 0}

    def _next_store() -> FakeMooncakeStore:
        st = attempts[attempt_idx["n"]]
        attempt_idx["n"] += 1
        return st

    retry_client = MooncakePoolClient(
        MooncakeTenantConfig(
            tenant="block",
            master_server_address="127.0.0.1:50151",
            protocol="tcp",
            ascend_device=1,
        ),
        store_factory=_next_store,
        acl_init_fn=lambda proto, dev: (acl_retry_calls.append((proto, dev)), True)[1],
        openssl_preload_fn=lambda: [],
    )
    retry_client.connect()
    try:
        assert acl_retry_calls == [("tcp", 1)]
        assert attempts[0].closed is True
        assert retry_client.connected is True and retry_client.healthy is True
    finally:
        retry_client.close()

    # 3. protocol="ascend" eagerly invokes comm_res_loader and acl_init_fn before setup().
    ascend_events: list[str] = []

    class _RecordingStore(FakeMooncakeStore):
        def setup(self, *args: object, **kwargs: object) -> int:
            ascend_events.append("setup")
            return super().setup(*args, **kwargs)

    ascend_client = MooncakePoolClient(
        MooncakeTenantConfig(
            tenant="block",
            master_server_address="127.0.0.1:50151",
            protocol="ascend",
            ascend_device=2,
        ),
        store_factory=_RecordingStore,
        acl_init_fn=lambda proto, dev: (ascend_events.append(f"acl:{proto}:{dev}"), True)[1],
        openssl_preload_fn=lambda: [],
        comm_res_loader=lambda dev: (ascend_events.append(f"comm_res:{dev}"), None)[1],
    )
    ascend_client.connect()
    try:
        assert ascend_events == ["comm_res:2", "acl:ascend:2", "setup"]
    finally:
        ascend_client.close()
