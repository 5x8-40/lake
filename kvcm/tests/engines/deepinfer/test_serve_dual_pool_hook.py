"""DeepInfer `serve.py` 零侵入双池 Mooncake 钩子（serve_dual_pool_hook + sitecustomize）单测。"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from kvcm.engines.deepinfer.serve_dual_pool_hook import (
    DualPoolMooncakeProxy,
    create_dual_pool_proxy_from_env,
    install_dual_pool_hook,
    is_swa_key,
    uninstall_dual_pool_hook,
)

pytestmark = pytest.mark.smoke


# ---------------------------------------------------------------------------
# 测试桩
# ---------------------------------------------------------------------------


class _FakeMooncakeClient:
    """模拟单池 Mooncake store（支持单对象、批量零拷贝与并发栅栏校验）。"""

    def __init__(self, name: str, *, barrier: threading.Barrier | None = None) -> None:
        self.name = name
        self.barrier = barrier
        self.data: dict[str, bytes] = {}
        self.ptr_records: list[tuple[str, str, int, int]] = []
        self.registered: dict[int, int] = {}
        self.fail_register_rc: int = 0
        self.closed = False
        self.put_rc_overrides: dict[str, int] = {}
        self.get_rc_overrides: dict[str, int] = {}
        self.exist_rc_overrides: dict[str, int] = {}
        self.calls: list[tuple[str, Any]] = []

    def put(self, key: str, payload: bytes) -> int:
        self.calls.append(("put", key))
        if key in self.put_rc_overrides:
            return self.put_rc_overrides[key]
        self.data[key] = bytes(payload)
        return 0

    def get(self, key: str) -> bytes | None:
        self.calls.append(("get", key))
        return self.data.get(key)

    def put_batch(self, keys: list[str], payloads: list[bytes]) -> list[int]:
        self.calls.append(("put_batch", list(keys)))
        if self.barrier is not None:
            self.barrier.wait(timeout=3.0)
        rcs: list[int] = []
        for k, p in zip(keys, payloads):
            if k in self.put_rc_overrides:
                rcs.append(self.put_rc_overrides[k])
            else:
                self.data[k] = bytes(p)
                rcs.append(0)
        return rcs

    def batch_put_from(
        self, names: list[str], ptrs: list[int], sizes: list[int]
    ) -> list[int]:
        self.calls.append(("batch_put_from", list(names)))
        if self.barrier is not None:
            self.barrier.wait(timeout=3.0)
        rcs: list[int] = []
        for k, ptr, sz in zip(names, ptrs, sizes):
            self.ptr_records.append(("put_from", k, ptr, sz))
            rc = self.put_rc_overrides.get(k, 0)
            if rc == 0:
                self.data[k] = f"{self.name}:{k}:{ptr}:{sz}".encode("utf-8")
            rcs.append(rc)
        return rcs

    def batch_get_into(
        self, names: list[str], ptrs: list[int], sizes: list[int]
    ) -> list[int]:
        self.calls.append(("batch_get_into", list(names)))
        if self.barrier is not None:
            self.barrier.wait(timeout=3.0)
        rcs: list[int] = []
        for k, ptr, sz in zip(names, ptrs, sizes):
            self.ptr_records.append(("get_into", k, ptr, sz))
            if k in self.get_rc_overrides:
                rcs.append(self.get_rc_overrides[k])
            elif k in self.data:
                rcs.append(sz)
            else:
                rcs.append(-704)
        return rcs

    def batch_is_exist(self, keys: list[str]) -> list[int]:
        self.calls.append(("batch_is_exist", list(keys)))
        if self.barrier is not None:
            self.barrier.wait(timeout=3.0)
        rcs: list[int] = []
        for k in keys:
            if k in self.exist_rc_overrides:
                rcs.append(self.exist_rc_overrides[k])
            else:
                rcs.append(1 if k in self.data else 0)
        return rcs

    def is_exist(self, key: str) -> int:
        self.calls.append(("is_exist", key))
        if key in self.exist_rc_overrides:
            return self.exist_rc_overrides[key]
        return 1 if key in self.data else 0

    def remove(self, key: str) -> int:
        self.calls.append(("remove", key))
        if key in self.data:
            del self.data[key]
            return 0
        return -704

    def register_buffer(self, ptr: int, size: int) -> int:
        if self.fail_register_rc != 0:
            return self.fail_register_rc
        self.registered[ptr] = size
        return 0

    def unregister_buffer(self, ptr: int) -> int:
        self.registered.pop(ptr, None)
        return 0

    def close(self) -> None:
        self.closed = True


class _DummyWorker:
    pass


# ---------------------------------------------------------------------------
# 1. 路由：单对象与混合顺序批量接口
# ---------------------------------------------------------------------------


def test_single_item_routing_kv_vs_st() -> None:
    assert is_swa_key("req1/layer0.st") is True
    assert is_swa_key("req1/page0.kv") is False
    assert is_swa_key("req1/page0.st.kv") is False

    blk = _FakeMooncakeClient("block")
    swa = _FakeMooncakeClient("swa")
    with DualPoolMooncakeProxy(blk, swa) as proxy:
        assert proxy.put("p0.kv", b"block-payload") == 0
        assert proxy.put("a128.st", b"swa-payload") == 0
        assert proxy.put("plain-key", b"fallback-block") == 0

        assert set(blk.data.keys()) == {"p0.kv", "plain-key"}
        assert set(swa.data.keys()) == {"a128.st"}

        assert proxy.get("p0.kv") == b"block-payload"
        assert proxy.get("a128.st") == b"swa-payload"
        assert proxy.get("missing.st") is None
        assert proxy.get("missing.kv") is None

        assert proxy.is_exist("p0.kv") == 1
        assert proxy.is_exist("a128.st") == 1
        assert proxy.is_exist("missing.st") == 0

        assert proxy.remove("p0.kv") == 0
        assert proxy.remove("a128.st") == 0
        assert proxy.is_exist("p0.kv") == 0
        assert proxy.is_exist("a128.st") == 0

    assert blk.closed is True
    assert swa.closed is True


def test_mixed_order_batch_apis_reassemble_in_original_order_and_run_concurrently() -> None:
    barrier = threading.Barrier(2)
    blk = _FakeMooncakeClient("block", barrier=barrier)
    swa = _FakeMooncakeClient("swa", barrier=barrier)

    with DualPoolMooncakeProxy(blk, swa) as proxy:
        # 1. put_batch（混合顺序 + 返回单个 int 状态码，首个非零错误按原序传播）
        blk.put_rc_overrides["k2.kv"] = -200
        swa.put_rc_overrides["s4.st"] = -500
        keys = ["k0.kv", "s1.st", "k2.kv", "s3.st", "s4.st", "k5.kv"]
        vals = [b"00", b"111", b"2222", b"33333", b"444444", b"5555555"]
        rc = proxy.put_batch(keys, vals)
        assert type(rc) is int and rc == -200
        assert set(blk.data.keys()) == {"k0.kv", "k5.kv"}
        assert set(swa.data.keys()) == {"s1.st", "s3.st"}

        # 2. batch_put_from（并发派发 + 原序返回码）
        blk.put_rc_overrides.clear()
        swa.put_rc_overrides.clear()
        blk.put_rc_overrides["b3.kv"] = -10
        names = ["s0.st", "b1.kv", "s2.st", "b3.kv", "b4.kv"]
        ptrs = [0x1000, 0x2000, 0x3000, 0x4000, 0x5000]
        sizes = [128, 4096, 256, 4096, 8192]
        put_rcs = proxy.batch_put_from(names, ptrs, sizes)
        assert put_rcs == [0, 0, 0, -10, 0]
        assert [r[1] for r in blk.ptr_records] == ["b1.kv", "b3.kv", "b4.kv"]
        assert [r[1] for r in swa.ptr_records] == ["s0.st", "s2.st"]

        # 3. batch_is_exist（并发派发 + 原序返回码）
        exist_keys = ["b3.kv", "s0.st", "b1.kv", "absent.st", "b4.kv", "s2.st"]
        exist_rcs = proxy.batch_is_exist(exist_keys)
        assert exist_rcs == [0, 1, 1, 0, 1, 1]

        # 4. batch_get_into（并发派发 + 原序返回码：成功返回读取字节数，miss 返回 -704）
        get_names = ["b3.kv", "s2.st", "b4.kv", "absent.st", "b1.kv", "s0.st"]
        get_ptrs = [0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5]
        get_sizes = [4096, 256, 8192, 128, 4096, 128]
        get_rcs = proxy.batch_get_into(get_names, get_ptrs, get_sizes)
        assert get_rcs == [-704, 256, 8192, -704, 4096, 128]

        # 5. 空列表与单池批量边界
        empty_rc = proxy.put_batch([], [])
        assert type(empty_rc) is int and empty_rc == 0
        assert proxy.batch_put_from([], [], []) == []
        assert proxy.batch_get_into([], [], []) == []
        assert proxy.batch_is_exist([]) == []

        blk.barrier = None
        swa.barrier = None
        assert proxy.batch_is_exist(["b1.kv", "b3.kv"]) == [1, 0]
        assert proxy.batch_is_exist(["s0.st", "absent.st"]) == [1, 0]


def test_put_batch_returns_single_int_for_scalar_and_sequence_backends() -> None:
    """put_batch 兼容底层返回 int / list[int] / tuple[int, ...]，始终返回单个 int 状态码。"""

    class _ScalarPutBatchStore:
        def __init__(self, rc: int = 0) -> None:
            self.rc = rc
            self.data: dict[str, bytes] = {}

        def put_batch(self, keys: list[str], payloads: list[bytes]) -> int:
            if self.rc == 0:
                for k, p in zip(keys, payloads):
                    self.data[k] = bytes(p)
            return self.rc

    class _TuplePutBatchStore:
        def __init__(self, overrides: dict[str, int] | None = None) -> None:
            self.overrides = dict(overrides or {})
            self.data: dict[str, bytes] = {}

        def put_batch(self, keys: list[str], payloads: list[bytes]) -> tuple[int, ...]:
            out: list[int] = []
            for k, p in zip(keys, payloads):
                rc = self.overrides.get(k, 0)
                if rc == 0:
                    self.data[k] = bytes(p)
                out.append(rc)
            return tuple(out)

    # 1. 双侧均返回标量 int（对齐 Mooncake C++ MooncakeDistributedStore.put_batch() -> int）
    blk_scalar = _ScalarPutBatchStore(rc=0)
    swa_scalar = _ScalarPutBatchStore(rc=0)
    with DualPoolMooncakeProxy(blk_scalar, swa_scalar) as proxy:
        # 单池 .kv
        rc_kv = proxy.put_batch(["a.kv", "b.kv"], [b"11", b"22"])
        assert type(rc_kv) is int and int(rc_kv) == 0
        # 单池 .st
        rc_st = proxy.put_batch(["c.st"], [b"333"])
        assert type(rc_st) is int and int(rc_st) == 0
        # 混合 .kv + .st 全成功
        rc_mix = proxy.put_batch(["d.kv", "e.st", "f.kv"], [b"4", b"55", b"666"])
        assert type(rc_mix) is int and int(rc_mix) == 0
        assert set(blk_scalar.data.keys()) == {"a.kv", "b.kv", "d.kv", "f.kv"}
        assert set(swa_scalar.data.keys()) == {"c.st", "e.st"}

        # SWA 失败、Block 成功 → 返回 SWA 的错误码
        swa_scalar.rc = -500
        rc_swa_fail = proxy.put_batch(["g.kv", "h.st"], [b"7", b"8"])
        assert type(rc_swa_fail) is int and int(rc_swa_fail) == -500

        # 双侧均失败 → 按输入原序返回首个非零错误码（h.st 在前返回 -500，g.kv 在前返回 -200）
        blk_scalar.rc = -200
        assert proxy.put_batch(["h.st", "g.kv"], [b"8", b"7"]) == -500
        assert proxy.put_batch(["g.kv", "h.st"], [b"7", b"8"]) == -200

    # 2. 混合底层返回形态：一侧标量 int，另一侧 tuple[int, ...] / list[int]
    blk_mixed = _ScalarPutBatchStore(rc=0)
    swa_tuple = _TuplePutBatchStore(overrides={"bad.st": -705})
    with DualPoolMooncakeProxy(blk_mixed, swa_tuple) as proxy:
        rc_ok = proxy.put_batch(["p0.kv", "ok.st"], [b"aa", b"bb"])
        assert type(rc_ok) is int and int(rc_ok) == 0

        rc_err = proxy.put_batch(["p1.kv", "ok2.st", "bad.st"], [b"a", b"b", b"c"])
        assert type(rc_err) is int and int(rc_err) == -705


def test_put_batch_falls_back_to_put_when_store_has_no_put_batch() -> None:
    class _PutOnlyStore:
        def __init__(self, fail_key: str | None = None) -> None:
            self.items: dict[str, bytes] = {}
            self.fail_key = fail_key

        def put(self, key: str, payload: bytes) -> int:
            if key == self.fail_key:
                return -200
            self.items[key] = bytes(payload)
            return 0

    b_store = _PutOnlyStore()
    s_store = _PutOnlyStore(fail_key="fail.st")
    with DualPoolMooncakeProxy(b_store, s_store) as proxy:
        rc_ok = proxy.put_batch(["a.kv", "b.st", "c.kv"], [b"1", b"22", b"333"])
        assert type(rc_ok) is int and rc_ok == 0
        assert b_store.items == {"a.kv": b"1", "c.kv": b"333"}
        assert s_store.items == {"b.st": b"22"}

        rc_fail = proxy.put_batch(["d.kv", "fail.st"], [b"4", b"5"])
        assert type(rc_fail) is int and rc_fail == -200


def test_per_pool_stats_and_buffer_registration() -> None:
    blk = _FakeMooncakeClient("block")
    swa = _FakeMooncakeClient("swa")
    with DualPoolMooncakeProxy(blk, swa) as proxy:
        # register_buffer 成功注册到两池
        assert proxy.register_buffer(0x10000, 65536) == 0
        assert blk.registered == {0x10000: 65536}
        assert swa.registered == {0x10000: 65536}

        # SWA 注册失败时回滚 block 注册
        swa.fail_register_rc = -12
        assert proxy.register_buffer(0x20000, 4096) == -12
        assert 0x20000 not in blk.registered
        assert 0x20000 not in swa.registered
        swa.fail_register_rc = 0
        assert proxy.unregister_buffer(0x10000) == 0
        assert blk.registered == {} and swa.registered == {}

        # 单条 + 批量统计互不串池
        proxy.put("p0.kv", b"a" * 100)
        proxy.put("s0.st", b"b" * 40)
        blk.put_rc_overrides["p1.kv"] = -200
        proxy.put("p1.kv", b"c" * 50)
        proxy.get("p0.kv")
        proxy.get("missing.kv")
        proxy.get("s0.st")
        proxy.batch_put_from(["p2.kv", "s1.st"], [0x1, 0x2], [200, 60])
        proxy.batch_get_into(["p2.kv", "s1.st", "nope.st"], [0x1, 0x2, 0x3], [200, 60, 60])
        proxy.batch_is_exist(["p0.kv", "s0.st", "nope.st"])
        proxy.remove("p0.kv")

        snap = proxy.stats()
        assert snap["block"]["puts"] == 3
        assert snap["block"]["put_bytes"] == 300
        assert snap["block"]["put_errors"] == 1
        assert snap["block"]["gets"] == 3
        assert snap["block"]["get_hits"] == 2
        assert snap["block"]["get_misses"] == 1
        assert snap["block"]["get_bytes"] == 300
        assert snap["block"]["exists_calls"] == 1
        assert snap["block"]["exists_hits"] == 1
        assert snap["block"]["removes"] == 1
        assert snap["block"]["batch_put_calls"] == 1
        assert snap["block"]["batch_get_calls"] == 1
        assert snap["block"]["batch_exists_calls"] == 1

        assert snap["swa"]["puts"] == 2
        assert snap["swa"]["put_bytes"] == 100
        assert snap["swa"]["put_errors"] == 0
        assert snap["swa"]["gets"] == 3
        assert snap["swa"]["get_hits"] == 2
        assert snap["swa"]["get_misses"] == 1
        assert snap["swa"]["get_bytes"] == 100
        assert snap["swa"]["exists_calls"] == 2
        assert snap["swa"]["exists_hits"] == 1
        assert snap["swa"]["removes"] == 0

        # stats() 返回快照拷贝，修改不影响内部计数
        snap["block"]["puts"] = 999
        assert proxy.stats()["block"]["puts"] == 3


# ---------------------------------------------------------------------------
# 2. create_dual_pool_proxy_from_env：配置、setup 双签名、缓存与 Ascend 环境
# ---------------------------------------------------------------------------


def test_create_dual_pool_proxy_from_env_positional_and_dict_setup_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "MOONCAKE_BLOCK_MASTER",
        "MOONCAKE_BLOCK_META",
        "MOONCAKE_SWA_MASTER",
        "MOONCAKE_SWA_META",
        "MOONCAKE_HOST",
        "MOONCAKE_BLOCK_HOST",
        "MOONCAKE_SWA_HOST",
        "MOONCAKE_PROTOCOL",
        "MOONCAKE_RDMA_DEVICES",
        "MOONCAKE_SEGMENT_BYTES",
        "MOONCAKE_BLOCK_SEGMENT_BYTES",
        "MOONCAKE_SWA_SEGMENT_BYTES",
        "MOONCAKE_LOCAL_BUF",
        "MOONCAKE_DEVICE",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("MOONCAKE_BLOCK_MASTER", "10.0.0.10:50151")
    monkeypatch.setenv("MOONCAKE_BLOCK_META", "http://10.0.0.10:8081/metadata")
    monkeypatch.setenv("MOONCAKE_SWA_MASTER", "10.0.0.10:50251")
    monkeypatch.setenv("MOONCAKE_SWA_META", "http://10.0.0.10:8082/metadata")
    monkeypatch.setenv("MOONCAKE_HOST", "10.0.0.10")
    monkeypatch.setenv("MOONCAKE_PROTOCOL", "tcp")
    monkeypatch.setenv("MOONCAKE_RDMA_DEVICES", "mlx5_0")
    monkeypatch.setenv("MOONCAKE_BLOCK_SEGMENT_BYTES", str(64 << 20))
    monkeypatch.setenv("MOONCAKE_SWA_SEGMENT_BYTES", "0")
    monkeypatch.setenv("MOONCAKE_LOCAL_BUF", str(32 << 20))
    monkeypatch.setitem(sys.modules, "torch_npu", None)  # 无 NPU 宿主机

    # 情形 A：7 参数位置版 setup(...)
    pos_calls: list[tuple[Any, ...]] = []

    class _PositionalStore:
        def setup(
            self,
            local_hostname: str,
            metadata_server: str,
            global_segment_size: int,
            local_buffer_size: int,
            protocol: str,
            device_name: str,
            master_server_address: str,
        ) -> int:
            pos_calls.append(
                (
                    local_hostname,
                    metadata_server,
                    global_segment_size,
                    local_buffer_size,
                    protocol,
                    device_name,
                    master_server_address,
                )
            )
            return 0

        def close(self) -> None:
            pass

    worker1 = _DummyWorker()
    proxy1 = create_dual_pool_proxy_from_env(worker1, store_factory=_PositionalStore)
    assert worker1._ext_kv_mc_client is proxy1  # type: ignore[attr-defined]
    # 再次调用直接命中 worker 缓存，不再创建新连接
    assert create_dual_pool_proxy_from_env(worker1, store_factory=_PositionalStore) is proxy1
    assert len(pos_calls) == 2
    assert pos_calls[0] == (
        "10.0.0.10",
        "http://10.0.0.10:8081/metadata",
        64 << 20,
        32 << 20,
        "tcp",
        "mlx5_0",
        "10.0.0.10:50151",
    )
    assert pos_calls[1] == (
        "10.0.0.10",
        "http://10.0.0.10:8082/metadata",
        0,
        32 << 20,
        "tcp",
        "mlx5_0",
        "10.0.0.10:50251",
    )
    proxy1.close()

    # 情形 B：单字典参数版 setup(cfg_dict)
    dict_calls: list[dict[str, Any]] = []

    class _DictStore:
        def setup(self, cfg: dict[str, Any]) -> int:
            dict_calls.append(dict(cfg))
            return 0

        def close(self) -> None:
            pass

    worker2 = _DummyWorker()
    proxy2 = create_dual_pool_proxy_from_env(worker2, store_factory=_DictStore)
    assert len(dict_calls) == 2
    assert dict_calls[0]["master_server_address"] == "10.0.0.10:50151"
    assert dict_calls[0]["metadata_server"] == "http://10.0.0.10:8081/metadata"
    assert dict_calls[0]["global_segment_size"] == 64 << 20
    assert dict_calls[1]["master_server_address"] == "10.0.0.10:50251"
    assert dict_calls[1]["metadata_server"] == "http://10.0.0.10:8082/metadata"
    assert dict_calls[1]["global_segment_size"] == 0
    proxy2.close()


def test_create_dual_pool_proxy_from_env_ascend_comm_res_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ep3 = '{"version":"1.3","npu":3}'
    (tmp_path / "ub_endpoint_npu_3.json").write_text(f"{ep3}\n", encoding="utf-8")

    monkeypatch.setenv("MOONCAKE_PROTOCOL", "ascend")
    monkeypatch.setenv("MOONCAKE_HOST", "10.0.0.10")
    monkeypatch.setenv("MOONCAKE_BLOCK_MASTER", "10.0.0.10:50151")
    monkeypatch.setenv("MOONCAKE_BLOCK_META", "http://10.0.0.10:8081/metadata")
    monkeypatch.setenv("MOONCAKE_SWA_MASTER", "10.0.0.10:50251")
    monkeypatch.setenv("MOONCAKE_SWA_META", "http://10.0.0.10:8082/metadata")
    monkeypatch.setenv("ASCEND_LOCAL_COMM_RES_PATH", str(tmp_path))
    monkeypatch.delenv("ASCEND_LOCAL_COMM_RES", raising=False)

    events: list[tuple[str, Any]] = []

    class _FakeNpu:
        @staticmethod
        def is_available() -> bool:
            return True

        @staticmethod
        def current_device() -> int:
            return 3

        @staticmethod
        def set_device(dev: int) -> None:
            events.append(("set_device", dev))

    torch_mod = types.ModuleType("torch")
    torch_mod.npu = _FakeNpu()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "torch", torch_mod)
    monkeypatch.setitem(sys.modules, "torch_npu", types.ModuleType("torch_npu"))

    created: list[Any] = []

    class _RecordingStore:
        def __init__(self) -> None:
            self.closed = False
            created.append(self)

        def setup(self, *args: Any) -> int:
            events.append(("setup", (args[6], os.environ.get("ASCEND_LOCAL_COMM_RES"))))
            return 0

        def close(self) -> None:
            self.closed = True

    worker = _DummyWorker()
    proxy = create_dual_pool_proxy_from_env(worker, store_factory=_RecordingStore)
    try:
        assert events[0] == ("set_device", 3)
        assert events[1] == ("setup", ("10.0.0.10:50151", ep3))
        assert events[2] == ("setup", ("10.0.0.10:50251", ep3))
        assert os.environ["ASCEND_LOCAL_COMM_RES"] == ep3
    finally:
        proxy.close()

    # 若 SWA setup 失败，应回滚关闭已连接的 block_store
    closed_stores: list[str] = []
    idx = [0]

    class _FailSecondStore:
        def __init__(self) -> None:
            self.my_id = idx[0]
            idx[0] += 1

        def setup(self, *args: Any) -> int:
            return 0 if self.my_id == 0 else -900

        def close(self) -> None:
            closed_stores.append(f"store-{self.my_id}")

    with pytest.raises(RuntimeError, match="rc=-900"):
        create_dual_pool_proxy_from_env(_DummyWorker(), store_factory=_FailSecondStore)
    assert "store-0" in closed_stores


# ---------------------------------------------------------------------------
# 3. install_dual_pool_hook (sys.meta_path) 与 sitecustomize.py 子进程自启
# ---------------------------------------------------------------------------


def test_install_dual_pool_hook_intercepts_fresh_import_via_meta_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mod_file = tmp_path / "prefix_cache_worker_hook.py"
    mod_file.write_text(
        (
            "def _get_mooncake_client(worker):\n"
            "    return ('original-single-pool', worker)\n"
        ),
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("KVSTORE_DUAL_POOL", "1")
    monkeypatch.delenv("MOONCAKE_PROTOCOL", raising=False)
    monkeypatch.setitem(sys.modules, "torch_npu", None)

    # 伪造 mooncake.store 使 create_dual_pool_proxy_from_env 离线可连
    setup_masters: list[str] = []

    class _FakeDistStore:
        def setup(self, *args: Any) -> int:
            setup_masters.append(args[6])
            return 0

        def put(self, key: str, payload: bytes) -> int:
            return 0

        def close(self) -> None:
            pass

    mc_pkg = types.ModuleType("mooncake")
    mc_store = types.ModuleType("mooncake.store")
    mc_store.MooncakeDistributedStore = _FakeDistStore  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", mc_pkg)
    monkeypatch.setitem(sys.modules, "mooncake.store", mc_store)

    sys.modules.pop("prefix_cache_worker_hook", None)
    importlib.invalidate_caches()
    install_dual_pool_hook()
    try:
        mod = importlib.import_module("prefix_cache_worker_hook")
        assert getattr(mod, "_dual_pool_hook_patched", False) is True

        worker = _DummyWorker()
        client = mod._get_mooncake_client(worker)
        assert isinstance(client, DualPoolMooncakeProxy)
        assert setup_masters == ["127.0.0.1:50151", "127.0.0.1:50251"]
        assert worker._ext_kv_mc_client is client  # type: ignore[attr-defined]
        client.close()

        # 动态关闭 KVSTORE_DUAL_POOL 时回退原函数
        monkeypatch.setenv("KVSTORE_DUAL_POOL", "0")
        assert mod._get_mooncake_client(_DummyWorker())[0] == "original-single-pool"
    finally:
        uninstall_dual_pool_hook()
        sys.modules.pop("prefix_cache_worker_hook", None)


def test_sitecustomize_auto_installs_hook_in_subprocess(tmp_path: Path) -> None:
    """将 hook_shim 前置到 PYTHONPATH 并设 KVSTORE_DUAL_POOL=1 时，子进程自动拦截。"""
    hook_shim_dir = (
        Path(__file__).resolve().parents[3]
        / "kvcm"
        / "engines"
        / "deepinfer"
        / "hook_shim"
    )
    assert (hook_shim_dir / "sitecustomize.py").is_file()

    (tmp_path / "prefix_cache_worker_hook.py").write_text(
        (
            "def _get_mooncake_client(worker):\n"
            "    return 'original-single-pool'\n"
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(hook_shim_dir), str(tmp_path)])
    env["KVSTORE_DUAL_POOL"] = "1"

    # 启用 KVSTORE_DUAL_POOL=1：自动打补丁
    proc_on = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import prefix_cache_worker_hook as m; "
                "assert getattr(m, '_dual_pool_hook_patched', False) is True; "
                "assert callable(getattr(m, '_orig_get_mooncake_client', None))"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc_on.returncode == 0, proc_on.stderr or proc_on.stdout

    # 未启用 KVSTORE_DUAL_POOL：保持原样不拦截
    env_off = env.copy()
    env_off.pop("KVSTORE_DUAL_POOL", None)
    proc_off = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import prefix_cache_worker_hook as m; "
                "assert getattr(m, '_dual_pool_hook_patched', False) is False; "
                "assert m._get_mooncake_client(object()) == 'original-single-pool'"
            ),
        ],
        env=env_off,
        capture_output=True,
        text=True,
    )
    assert proc_off.returncode == 0, proc_off.stderr or proc_off.stdout


def test_preload_openssl_globally_uses_rtld_global_and_ignores_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_preload_openssl_globally 使用 RTLD_GLOBAL 预加载且缺库时静默忽略 OSError。"""
    import ctypes
    from kvcm.backends.mooncake import client as mc_client

    calls: list[tuple[str, int]] = []

    def _fake_cdll_ok(path: str, mode: int = 0) -> object:
        calls.append((path, mode))
        return object()

    monkeypatch.setattr(ctypes, "CDLL", _fake_cdll_ok)
    loaded = mc_client._preload_openssl_globally()
    assert loaded == ["/usr/lib64/libcrypto.so.3", "/usr/lib64/libssl.so.3"]
    assert calls == [
        ("/usr/lib64/libcrypto.so.3", ctypes.RTLD_GLOBAL),
        ("/usr/lib64/libssl.so.3", ctypes.RTLD_GLOBAL),
    ]

    # 部分/全部路径不存在时静默忽略 OSError
    calls.clear()

    def _fake_cdll_partial(path: str, mode: int = 0) -> object:
        calls.append((path, mode))
        if path.endswith("libcrypto.so.3"):
            raise OSError("cannot open shared object file")
        return object()

    monkeypatch.setattr(ctypes, "CDLL", _fake_cdll_partial)
    assert mc_client._preload_openssl_globally() == ["/usr/lib64/libssl.so.3"]
    assert len(calls) == 2

    def _fake_cdll_all_missing(path: str, mode: int = 0) -> object:
        raise OSError(f"{path}: No such file or directory")

    monkeypatch.setattr(ctypes, "CDLL", _fake_cdll_all_missing)
    assert mc_client._preload_openssl_globally() == []

    # 验证 StoreClient.connect() 与 create_dual_pool_proxy_from_env() 均在 setup 前触发预加载
    events: list[str] = []

    def _recording_preload() -> list[str]:
        events.append("preload_openssl")
        return []

    monkeypatch.setattr(mc_client, "_preload_openssl_globally", _recording_preload)
    monkeypatch.setitem(sys.modules, "torch_npu", None)

    class _RecordingStore:
        def setup(self, *args: Any) -> int:
            events.append("setup")
            return 0

        def close(self) -> None:
            pass

    mc_pkg = types.ModuleType("mooncake")
    mc_store = types.ModuleType("mooncake.store")
    mc_store.MooncakeDistributedStore = _RecordingStore  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mooncake", mc_pkg)
    monkeypatch.setitem(sys.modules, "mooncake.store", mc_store)

    sc = mc_client.StoreClient()
    sc.connect(
        local_hostname="127.0.0.1:18111",
        master_server_address="127.0.0.1:50151",
        protocol="tcp",
    )
    sc.close()
    assert events == ["preload_openssl", "setup"]

    events.clear()
    monkeypatch.setenv("MOONCAKE_PROTOCOL", "tcp")
    monkeypatch.setenv("MOONCAKE_BLOCK_MASTER", "127.0.0.1:50151")
    monkeypatch.setenv("MOONCAKE_BLOCK_META", "http://127.0.0.1:8081/metadata")
    monkeypatch.setenv("MOONCAKE_SWA_MASTER", "127.0.0.1:50251")
    monkeypatch.setenv("MOONCAKE_SWA_META", "http://127.0.0.1:8082/metadata")
    proxy = create_dual_pool_proxy_from_env(_DummyWorker(), store_factory=_RecordingStore)
    proxy.close()
    assert events == ["preload_openssl", "setup", "setup"]


def test_install_dual_pool_hook_patches_attach_worker_prefix_hooks_and_loaded_workers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """install_dual_pool_hook 包装 attach_worker_prefix_hooks 并补挂遗漏的 ext_kvstore_exists。"""
    mod_file = tmp_path / "prefix_cache_worker_hook.py"
    mod_file.write_text(
        (
            "attach_calls = 0\n"
            "\n"
            "def _get_mooncake_client(worker):\n"
            "    return ('orig', worker)\n"
            "\n"
            "def ext_kvstore_exists(self, keys):\n"
            "    return [True for _ in keys]\n"
            "\n"
            "def attach_worker_prefix_hooks(cls):\n"
            "    global attach_calls\n"
            "    attach_calls += 1\n"
            "    setattr(cls, 'store_prefix_blocks', lambda self: 'ok')\n"
            "    return cls\n"
        ),
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("KVSTORE_DUAL_POOL", "1")

    # 场景 A：已加载的 deepinfer.worker.base.WorkerBase / deepinfer.worker.worker.Worker
    # 先于 install_dual_pool_hook 存在且缺失 ext_kvstore_exists
    fake_base_mod = types.ModuleType("deepinfer.worker.base")
    fake_worker_mod = types.ModuleType("deepinfer.worker.worker")

    class _PreloadedWorkerBase:
        pass

    class _PreloadedWorker:
        pass

    fake_base_mod.WorkerBase = _PreloadedWorkerBase  # type: ignore[attr-defined]
    fake_worker_mod.Worker = _PreloadedWorker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepinfer.worker.base", fake_base_mod)
    monkeypatch.setitem(sys.modules, "deepinfer.worker.worker", fake_worker_mod)

    sys.modules.pop("prefix_cache_worker_hook", None)
    importlib.invalidate_caches()
    install_dual_pool_hook()
    try:
        mod = importlib.import_module("prefix_cache_worker_hook")
        # 1. 已加载的 WorkerBase / Worker 立即补挂 ext_kvstore_exists
        assert getattr(_PreloadedWorkerBase, "ext_kvstore_exists", None) is mod.ext_kvstore_exists
        assert getattr(_PreloadedWorker, "ext_kvstore_exists", None) is mod.ext_kvstore_exists

        # 2. 调用被包装的 attach_worker_prefix_hooks(cls) 自动挂上 ext_kvstore_exists
        class _FreshWorker:
            pass

        ret = mod.attach_worker_prefix_hooks(_FreshWorker)
        assert ret is _FreshWorker
        assert mod.attach_calls == 1
        assert hasattr(_FreshWorker, "store_prefix_blocks")
        assert getattr(_FreshWorker, "ext_kvstore_exists", None) is mod.ext_kvstore_exists
        assert _FreshWorker().ext_kvstore_exists(["a.kv", "b.st"]) == [True, True]

        # 3. 幂等：重复调用 install_dual_pool_hook 不会重复嵌套包装
        wrapped_fn = mod.attach_worker_prefix_hooks
        install_dual_pool_hook()
        assert mod.attach_worker_prefix_hooks is wrapped_fn

        class _AnotherWorker:
            pass

        mod.attach_worker_prefix_hooks(_AnotherWorker)
        assert mod.attach_calls == 2
        assert getattr(_AnotherWorker, "ext_kvstore_exists", None) is mod.ext_kvstore_exists

        # 4. 若 cls 已有自定义 ext_kvstore_exists，不覆盖
        def _custom_exists(self: Any, keys: list[str]) -> list[bool]:
            return [False for _ in keys]

        class _CustomWorker:
            ext_kvstore_exists = _custom_exists

        mod.attach_worker_prefix_hooks(_CustomWorker)
        assert _CustomWorker.ext_kvstore_exists is _custom_exists
    finally:
        uninstall_dual_pool_hook()
        mod_after = sys.modules.pop("prefix_cache_worker_hook", None)
        if mod_after is not None:
            assert not getattr(
                mod_after.attach_worker_prefix_hooks,
                "_dual_pool_ext_exists_wrapped",
                False,
            )


def test_batch_is_exist_normalizes_negative_error_codes_and_tracks_errors() -> None:
    """batch_is_exist 正常返回 1/0；底层负数错误码归零并计入 exists_errors，防 bool(-704)==True 误判。"""

    class _ErrExistStore:
        def __init__(self, responses: dict[str, int]) -> None:
            self._responses = responses

        def batch_is_exist(self, keys: list[str]) -> list[int]:
            return [self._responses[k] for k in keys]

        def close(self) -> None:
            pass

    blk = _ErrExistStore({"hit.kv": 1, "miss.kv": 0, "err1.kv": -704, "err2.kv": -1})
    swa = _ErrExistStore({"hit.st": 1, "miss.st": 0, "err.st": -710})

    with DualPoolMooncakeProxy(blk, swa) as proxy:
        keys = ["hit.kv", "err1.kv", "hit.st", "miss.kv", "err.st", "err2.kv", "miss.st"]
        res = proxy.batch_is_exist(keys)
        assert res == [1, 0, 1, 0, 0, 0, 0]
        # 确保每个元素均为 int，且 bool(h) 与真实命中严格一致
        assert all(type(x) is int for x in res)
        assert [bool(h) for h in res] == [True, False, True, False, False, False, False]

        st = proxy.stats()
        assert st["block"]["exists_calls"] == 4
        assert st["block"]["exists_hits"] == 1
        assert st["block"]["exists_errors"] == 2
        assert st["swa"]["exists_calls"] == 3
        assert st["swa"]["exists_hits"] == 1
        assert st["swa"]["exists_errors"] == 1
