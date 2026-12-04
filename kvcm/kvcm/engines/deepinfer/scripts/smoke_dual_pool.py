#!/usr/bin/env python3
"""DeepInfer 双池 Mooncake 实测冒烟脚本（支持 RDMA/Ascend/TCP 与离线 --self-test）。

目标数据面为 RDMA/DMA（RoCE/IB：``--protocol rdma``；昇腾 A2/A5 HIXL：``--protocol ascend``）；
``--protocol tcp`` 仅作无 RDMA 时的本地冒烟/退化基线。

覆盖 4 个阶段：
1. 双池并发读写（put / exists / get_into / delete）、大小不符报错与跨池隔离。
2. SWA 池容量压测与淘汰/满池背压（验证 block 池不受影响）。
3. 独立 SWA Master 断连故障注入、优雅降级（block 池继续正常服务）与重连恢复。
4. 单池先关闭、另一池继续工作与全量排空收尾。

用法示例：
  # 离线自检（无需 mooncake wheel，验证双池逻辑、global_segment_size>=0 与 NoF SSD 选项）
  python3 smoke_dual_pool.py --self-test

  # 无 NPU Linux 一键拉起纯 DRAM 双池（每池 1 GiB，TCP 退化基线）并跑全量实测
  python3 smoke_dual_pool.py --manage-cluster --preset smoke --protocol tcp

  # 生产目标 RDMA + 主 KV NoF SSD 模式（连接已挂载 NoF SSD 的 block Master 与 DRAM SWA Master）
  python3 smoke_dual_pool.py --protocol rdma --device-name mlx5_0 --host-ip 10.0.0.10 \
      --block-media nof_ssd --block-master 10.0.0.10:50151 --swa-master 10.0.0.10:50251

  # 昇腾 A2（非环回 IP + NPU 绑定）连接已启动的双池
  python3 smoke_dual_pool.py --protocol ascend --host-ip 10.0.0.10 \
      --block-master 10.0.0.10:50151 --swa-master 10.0.0.10:50251 \
      --ascend-device 6 --hccl-port-range 26300-26334
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
_KVCM_ROOT = _SCRIPTS_DIR.parents[3]
if str(_KVCM_ROOT) not in sys.path:
    sys.path.insert(0, str(_KVCM_ROOT))

from kvcm.engines.deepinfer.mooncake_backend import (
    STORAGE_MEDIA_DRAM,
    STORAGE_MEDIA_NOF_SSD,
    DualMooncakeConfig,
    DualMooncakeStorage,
    MooncakeClientOptions,
    MooncakeConnectionError,
    MooncakeErrorCode,
    MooncakePoolFullError,
    MooncakeSizeMismatchError,
    MooncakeStorageBackend,
    MooncakeTimeoutError,
)
from kvcm.engines.deepinfer.store import DeepInferConfig, MooncakePoolConfig


# ---------------------------------------------------------------------------
# 离线 --self-test 用的内存双池仿真（不依赖 mooncake wheel）
# ---------------------------------------------------------------------------


class _InMemoryPoolServer:
    """模拟单套独立 Master + Segment（支持容量上限、FIFO 淘汰与宕机开关）。"""

    def __init__(self, name: str, capacity_bytes: int, *, evict_on_full: bool = True) -> None:
        self.name = name
        self.capacity_bytes = capacity_bytes
        self.evict_on_full = evict_on_full
        self.alive = True
        self._lock = threading.Lock()
        self._data: dict[str, bytes] = {}
        self._used = 0

    def put(self, key: str, payload: bytes) -> int:
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            if key in self._data:
                return int(MooncakeErrorCode.OBJECT_ALREADY_EXISTS)
            size = len(payload)
            if size > self.capacity_bytes:
                return int(MooncakeErrorCode.NO_AVAILABLE_HANDLE)
            while self._used + size > self.capacity_bytes:
                if not self.evict_on_full or not self._data:
                    return int(MooncakeErrorCode.NO_AVAILABLE_HANDLE)
                oldest = next(iter(self._data))
                self._used -= len(self._data.pop(oldest))
            self._data[key] = bytes(payload)
            self._used += size
            return 0

    def get_buffer(self, key: str) -> bytes | None:
        with self._lock:
            if not self.alive:
                return None
            return self._data.get(key)

    def get_size(self, key: str) -> int:
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            val = self._data.get(key)
            if val is None:
                return int(MooncakeErrorCode.OBJECT_NOT_FOUND)
            return len(val)

    def is_exist(self, key: str) -> int:
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            return 1 if key in self._data else 0

    def remove(self, key: str, force: bool = False) -> int:
        del force
        with self._lock:
            if not self.alive:
                return int(MooncakeErrorCode.RPC_FAIL)
            val = self._data.pop(key, None)
            if val is None:
                return int(MooncakeErrorCode.OBJECT_NOT_FOUND)
            self._used -= len(val)
            return 0

    def health_check(self) -> int:
        return 0 if self.alive else 2


class _SelfTestStoreClient:
    """仿 ``StoreClient`` 生命周期，连接指定 ``_InMemoryPoolServer``。"""

    def __init__(self, server: _InMemoryPoolServer) -> None:
        self._server = server
        self._connected = False
        self.last_connect_kwargs: dict[str, Any] = {}

    def connect(self, **kwargs: Any) -> None:
        self.last_connect_kwargs = dict(kwargs)
        seg = kwargs.get("global_segment_size")
        assert isinstance(seg, int) and not isinstance(seg, bool) and seg >= 0, (
            f"global_segment_size must be >= 0, got {seg!r}"
        )
        if not self._server.alive:
            raise RuntimeError(
                f"store setup failed rc={int(MooncakeErrorCode.RPC_FAIL)} "
                f"master={kwargs.get('master_server_address')}"
            )
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def _s(self) -> _InMemoryPoolServer:
        if not self._connected:
            raise RuntimeError("not connected")
        return self._server


# ---------------------------------------------------------------------------
# 实测阶段
# ---------------------------------------------------------------------------


def _detect_host_ip(protocol: str) -> str:
    if protocol == "tcp":
        return "127.0.0.1"
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _stage1_crud_and_isolation(dual: DualMooncakeStorage, run_tag: str) -> None:
    print("[stage 1] dual-pool CRUD, concurrency & cross-pool isolation...", flush=True)
    block_keys: dict[str, bytes] = {}
    swa_keys: dict[str, bytes] = {}

    for i in range(8):
        bk = f"deepinfer/v1/smoke/model/layout-a/block/rank0/{run_tag}-b{i}"
        sk = f"deepinfer/v1/smoke/model/layout-a/swa/rank0/{run_tag}-s{i}"
        block_keys[bk] = os.urandom(4096 + i * 256)
        swa_keys[sk] = os.urandom(2048 + i * 128)

    def _put_all(backend: MooncakeStorageBackend, items: dict[str, bytes]) -> None:
        for k, v in items.items():
            backend.put(k, memoryview(v))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_b = pool.submit(_put_all, dual.block, block_keys)
        f_s = pool.submit(_put_all, dual.swa, swa_keys)
        f_b.result()
        f_s.result()

    # 校验同池命中与字节一致 + 跨池隔离
    for k, expected in block_keys.items():
        assert dual.block.exists(k), f"block key missing: {k}"
        assert not dual.swa.exists(k), f"cross-pool leak: block key {k} seen in swa"
        buf = bytearray(len(expected))
        assert dual.block.get_into(k, memoryview(buf)) is True
        assert bytes(buf) == expected, f"block payload mismatch for {k}"

    for k, expected in swa_keys.items():
        assert dual.swa.exists(k), f"swa key missing: {k}"
        assert not dual.block.exists(k), f"cross-pool leak: swa key {k} seen in block"
        buf = bytearray(len(expected))
        assert dual.swa.get_into(k, memoryview(buf)) is True
        assert bytes(buf) == expected, f"swa payload mismatch for {k}"

    # 校验明确 miss 返回 False 且不修改目标 buffer
    miss_key = f"deepinfer/v1/smoke/model/layout-a/block/rank0/{run_tag}-absent"
    sentinel_buf = bytearray(b"\xaa" * 1024)
    assert dual.block.get_into(miss_key, memoryview(sentinel_buf)) is False
    assert sentinel_buf == bytearray(b"\xaa" * 1024)

    # 校验长度不符抛 MooncakeSizeMismatchError 且不污染目标 buffer
    sample_key, sample_val = next(iter(block_keys.items()))
    wrong_buf = bytearray(b"\x55" * (len(sample_val) + 64))
    try:
        dual.block.get_into(sample_key, memoryview(wrong_buf))
    except MooncakeSizeMismatchError:
        pass
    else:
        raise AssertionError("expected MooncakeSizeMismatchError for mismatched target length")
    assert wrong_buf == bytearray(b"\x55" * (len(sample_val) + 64))

    # 校验 delete
    del_key = next(iter(swa_keys))
    assert dual.swa.delete(del_key, force=True) is True
    assert dual.swa.exists(del_key) is False
    assert dual.swa.delete(del_key, force=True) is False

    print("[stage 1] PASS", flush=True)


def _stage2_eviction_and_quota(
    dual: DualMooncakeStorage,
    run_tag: str,
    *,
    swa_capacity_bytes: int,
    object_bytes: int,
    lease_wait_s: float,
) -> None:
    print(
        f"[stage 2] SWA quota/eviction pressure (target~{swa_capacity_bytes}B, obj={object_bytes}B)...",
        flush=True,
    )
    # 先在 block 池放一条哨兵对象，验证 SWA 池满/淘汰绝不影响 block 池。
    sentinel_key = f"deepinfer/v1/smoke/model/layout-a/block/rank0/{run_tag}-sentinel"
    sentinel_payload = os.urandom(8192)
    dual.block.put(sentinel_key, memoryview(sentinel_payload))

    target_writes = max(4, int((swa_capacity_bytes * 1.2) // object_bytes) + 1)
    written_keys: list[str] = []
    hit_pool_full = False
    payload_template = os.urandom(object_bytes)

    for idx in range(target_writes):
        key = f"deepinfer/v1/smoke/model/layout-a/swa/rank0/{run_tag}-evict-{idx:04d}"
        try:
            dual.swa.put(key, memoryview(payload_template))
            written_keys.append(key)
        except MooncakePoolFullError:
            hit_pool_full = True
            break

    if lease_wait_s > 0 and not hit_pool_full:
        time.sleep(lease_wait_s)

    evicted_count = 0
    for key in written_keys[: max(1, len(written_keys) // 2)]:
        if not dual.swa.exists(key):
            evicted_count += 1

    # block 池哨兵必须依然完好可读
    readback = bytearray(len(sentinel_payload))
    assert dual.block.get_into(sentinel_key, memoryview(readback)) is True, (
        "block sentinel lost during SWA pressure"
    )
    assert bytes(readback) == sentinel_payload

    assert evicted_count > 0 or hit_pool_full, (
        f"expected SWA eviction or MooncakePoolFullError after writing {len(written_keys)} "
        f"objects ({len(written_keys) * object_bytes}B vs {swa_capacity_bytes}B)"
    )
    print(
        f"[stage 2] PASS (written={len(written_keys)}, evicted_sample={evicted_count}, "
        f"pool_full={hit_pool_full}, block_sentinel=OK)",
        flush=True,
    )


def _stage3_master_disconnect_and_degrade(
    dual_strict: DualMooncakeStorage,
    dual_degraded: DualMooncakeStorage,
    run_tag: str,
    *,
    kill_swa_master: Any,
    restart_swa_master: Any,
) -> None:
    print("[stage 3] independent SWA Master disconnect -> degrade -> reconnect...", flush=True)
    block_key = f"deepinfer/v1/smoke/model/layout-a/block/rank0/{run_tag}-survive"
    block_val = os.urandom(4096)
    swa_key = f"deepinfer/v1/smoke/model/layout-a/swa/rank0/{run_tag}-down"
    swa_val = os.urandom(2048)

    dual_strict.block.put(block_key, memoryview(block_val))
    dual_strict.swa.put(swa_key, memoryview(swa_val))

    # 故障注入：仅停止 SWA Master
    kill_swa_master()

    # 1) 严格模式：SWA 必须抛可识别连接/超时异常，不静默返回假 miss
    try:
        buf = bytearray(len(swa_val))
        dual_strict.swa.get_into(swa_key, memoryview(buf))
    except (MooncakeConnectionError, MooncakeTimeoutError):
        pass
    else:
        raise AssertionError("strict swa backend should raise connection/timeout error when Master is down")

    # 2) 降级模式：SWA 优雅降级（不崩溃调用方），同时 block 池持续正常读写
    deg_buf = bytearray(len(swa_val))
    assert dual_degraded.swa.get_into(swa_key, memoryview(deg_buf)) is False
    assert dual_degraded.swa.exists(swa_key) is False
    dual_degraded.swa.put(f"{swa_key}-new", memoryview(swa_val))
    assert dual_degraded.swa.is_degraded is True
    assert dual_degraded.swa.stats().degraded_ops >= 3

    # block 池未受任何影响
    blk_buf = bytearray(len(block_val))
    assert dual_degraded.block.get_into(block_key, memoryview(blk_buf)) is True
    assert bytes(blk_buf) == block_val
    blk_new_key = f"{block_key}-while-swa-down"
    dual_degraded.block.put(blk_new_key, memoryview(block_val))
    assert dual_degraded.block.exists(blk_new_key) is True
    assert dual_degraded.block.is_degraded is False

    # 3) 恢复 SWA Master 并验证安全重连
    restart_swa_master()
    dual_degraded.swa.reconnect()
    assert dual_degraded.swa.is_connected is True
    assert dual_degraded.swa.is_degraded is False

    recovered_key = f"{swa_key}-recovered"
    dual_degraded.swa.put(recovered_key, memoryview(swa_val))
    rec_buf = bytearray(len(swa_val))
    assert dual_degraded.swa.get_into(recovered_key, memoryview(rec_buf)) is True
    assert bytes(rec_buf) == swa_val

    print("[stage 3] PASS", flush=True)


def _stage4_independent_shutdown(dual: DualMooncakeStorage, run_tag: str) -> None:
    print("[stage 4] independent SWA close while block keeps serving...", flush=True)
    assert dual.swa.close() is True
    assert dual.swa.is_connected is False

    # 关闭 swa 后，block 池仍可完整读写删
    k = f"deepinfer/v1/smoke/model/layout-a/block/rank0/{run_tag}-post-swa-close"
    v = os.urandom(2048)
    dual.block.put(k, memoryview(v))
    out = bytearray(len(v))
    assert dual.block.get_into(k, memoryview(out)) is True
    assert bytes(out) == v
    assert dual.block.delete(k, force=True) is True

    assert dual.block.close() is True
    assert dual.block.is_connected is False
    print("[stage 4] PASS", flush=True)


def run_self_test() -> int:
    run_tag = f"selftest-{uuid.uuid4().hex[:8]}"
    block_srv = _InMemoryPoolServer("block", capacity_bytes=16 * 1024 * 1024)
    swa_srv = _InMemoryPoolServer("swa", capacity_bytes=2 * 1024 * 1024)

    pools = DeepInferConfig(
        block=MooncakePoolConfig(master_address="127.0.0.1:50151", segment_bytes=16 * 1024 * 1024),
        swa=MooncakePoolConfig(master_address="127.0.0.1:50251", segment_bytes=2 * 1024 * 1024),
    )

    # 额外校验：global_segment_size > 0 与 block storage_media="nof_ssd" 配置构造合法
    nof_opt = MooncakeClientOptions(
        pool_name="block",
        local_hostname="127.0.0.1:18119",
        storage_media=STORAGE_MEDIA_NOF_SSD,
        global_segment_size=64 * 1024 * 1024,
    )
    assert nof_opt.effective_replica_num == 0
    assert nof_opt.effective_nof_replica_num == 1
    assert nof_opt.global_segment_size == 64 * 1024 * 1024

    dual_strict = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname="127.0.0.1:18111",
                degrade_on_error=False,
                global_segment_size=0,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname="127.0.0.1:18211",
                degrade_on_error=False,
                global_segment_size=0,
            ),
            block_admin_url="http://127.0.0.1:9103",
            swa_admin_url="http://127.0.0.1:9203",
        ),
        block_client_factory=lambda: _SelfTestStoreClient(block_srv),
        swa_client_factory=lambda: _SelfTestStoreClient(swa_srv),
    )
    dual_degraded = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname="127.0.0.1:18112",
                degrade_on_error=True,
                reconnect_backoff_s=30.0,
                global_segment_size=16 * 1024 * 1024,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname="127.0.0.1:18212",
                degrade_on_error=True,
                reconnect_backoff_s=30.0,
                global_segment_size=0,
            ),
        ),
        block_client_factory=lambda: _SelfTestStoreClient(block_srv),
        swa_client_factory=lambda: _SelfTestStoreClient(swa_srv),
    )

    dual_strict.connect_all()
    dual_degraded.connect_all()
    try:
        _stage1_crud_and_isolation(dual_strict, run_tag)
        _stage2_eviction_and_quota(
            dual_strict,
            run_tag,
            swa_capacity_bytes=2 * 1024 * 1024,
            object_bytes=256 * 1024,
            lease_wait_s=0.0,
        )
        _stage3_master_disconnect_and_degrade(
            dual_strict,
            dual_degraded,
            run_tag,
            kill_swa_master=lambda: setattr(swa_srv, "alive", False),
            restart_swa_master=lambda: setattr(swa_srv, "alive", True),
        )
        _stage4_independent_shutdown(dual_degraded, run_tag)
    finally:
        dual_strict.close_all()
        dual_degraded.close_all()

    print("ALL SELF-TEST STAGES PASSED", flush=True)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="DeepInfer dual-pool Mooncake real smoke test (RDMA / Ascend / TCP fallback)."
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Run offline self-test with in-memory fake dual-pool servers (no mooncake wheel needed)",
    )
    p.add_argument(
        "--manage-cluster",
        action="store_true",
        help="Auto-start/stop local dual-pool Masters & Store Services via start_dual_pool.sh",
    )
    p.add_argument(
        "--preset",
        default="smoke",
        help="Cluster preset when --manage-cluster is set (smoke | small-16g | small-64g | block-nof-ssd)",
    )
    p.add_argument("--run-dir", default="/tmp/deepinfer-mooncake", help="Runtime dir for managed cluster")
    p.add_argument(
        "--protocol",
        default=os.environ.get("PROTOCOL", "tcp"),
        help="rdma | ascend | tcp (target data plane is rdma/ascend; tcp is smoke/fallback only)",
    )
    p.add_argument("--device-name", default=os.environ.get("DEVICE_NAME", ""), help="RDMA device name")
    p.add_argument("--host-ip", default=os.environ.get("HOST_IP", ""), help="Local advertise IPv4")
    p.add_argument("--block-master", default="", help="Block pool Master host:port")
    p.add_argument("--swa-master", default="", help="SWA pool Master host:port")
    p.add_argument("--block-metadata", default="P2PHANDSHAKE", help="Block pool metadata server")
    p.add_argument("--swa-metadata", default="P2PHANDSHAKE", help="SWA pool metadata server")
    p.add_argument(
        "--block-media",
        default="",
        choices=("", STORAGE_MEDIA_DRAM, STORAGE_MEDIA_NOF_SSD),
        help="Block pool storage media: dram | nof_ssd (default: auto from cluster.env or dram)",
    )
    p.add_argument(
        "--block-nof-fallback-dram",
        action="store_true",
        help="Fallback block puts to DRAM replica when SDK ReplicateConfig lacks nof_replica_num",
    )
    p.add_argument(
        "--block-worker-segment-bytes",
        type=int,
        default=0,
        help="Worker global_segment_size for block pool (bytes >= 0, default: 0 pure client)",
    )
    p.add_argument(
        "--swa-worker-segment-bytes",
        type=int,
        default=0,
        help="Worker global_segment_size for SWA pool (bytes >= 0, default: 0 pure client)",
    )
    p.add_argument("--block-worker-port", type=int, default=18111, help="Worker TE port for block client")
    p.add_argument("--swa-worker-port", type=int, default=18211, help="Worker TE port for SWA client")
    p.add_argument("--ascend-device", default="", help="Physical NPU id for worker (protocol=ascend)")
    p.add_argument("--hccl-port-range", default="", help="HCCL_NPU_SOCKET_PORT_RANGE for worker")
    p.add_argument(
        "--swa-segment-bytes",
        type=int,
        default=None,
        help="SWA pool capacity for stage 2 (auto-read from cluster.env when --manage-cluster, else 1 GiB)",
    )
    p.add_argument("--eviction-object-bytes", type=int, default=16 * 1024 * 1024, help="Object size for stage 2")
    p.add_argument("--lease-wait-s", type=float, default=6.0, help="Wait seconds for lease expiry in stage 2")
    p.add_argument("--skip-eviction", action="store_true", help="Skip stage 2 eviction/quota pressure test")
    p.add_argument("--skip-fault-injection", action="store_true", help="Skip stage 3 SWA Master kill test")
    return p.parse_args(argv)


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return run_self_test()

    if args.protocol == "ascend":
        if args.ascend_device:
            os.environ["ASCEND_RT_VISIBLE_DEVICES"] = args.ascend_device
        if args.hccl_port_range:
            os.environ["HCCL_NPU_SOCKET_PORT_RANGE"] = args.hccl_port_range

    host_ip = args.host_ip or _detect_host_ip(args.protocol)
    block_master = args.block_master or f"{host_ip}:50151"
    swa_master = args.swa_master or f"{host_ip}:50251"
    run_tag = f"real-{uuid.uuid4().hex[:8]}"

    managed = args.manage_cluster
    if managed:
        subprocess.run(
            [
                "bash",
                str(_SCRIPTS_DIR / "start_dual_pool.sh"),
                "--preset",
                args.preset,
                "--protocol",
                args.protocol,
                "--host-ip",
                host_ip,
                "--run-dir",
                args.run_dir,
            ],
            check=True,
        )

    cluster_env = _read_env_file(Path(args.run_dir) / "cluster.env") if managed else {}
    swa_segment_bytes = (
        args.swa_segment_bytes
        if args.swa_segment_bytes is not None
        else int(cluster_env.get("SWA_SEGMENT_BYTES", str(1024**3)))
    )
    block_segment_bytes = int(cluster_env.get("BLOCK_SEGMENT_BYTES", str(1024**3)))
    block_media = args.block_media or cluster_env.get("BLOCK_SEGMENT_TYPE", STORAGE_MEDIA_DRAM)
    block_pool_segment_bytes = (
        block_segment_bytes
        if block_segment_bytes > 0
        else (1024**3 if block_media == STORAGE_MEDIA_NOF_SSD else block_segment_bytes)
    )
    block_metadata = (
        cluster_env.get("BLOCK_METADATA_SERVER", args.block_metadata)
        if managed and args.block_metadata == "P2PHANDSHAKE"
        else args.block_metadata
    )
    swa_metadata = (
        cluster_env.get("SWA_METADATA_SERVER", args.swa_metadata)
        if managed and args.swa_metadata == "P2PHANDSHAKE"
        else args.swa_metadata
    )

    pools = DeepInferConfig(
        block=MooncakePoolConfig(
            master_address=block_master,
            segment_bytes=block_pool_segment_bytes,
            metadata_server=block_metadata,
        ),
        swa=MooncakePoolConfig(
            master_address=swa_master,
            segment_bytes=swa_segment_bytes,
            metadata_server=swa_metadata,
        ),
    )

    dual_strict = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname=f"{host_ip}:{args.block_worker_port}",
                protocol=args.protocol,
                device_name=args.device_name,
                ascend_device=0,
                global_segment_size=args.block_worker_segment_bytes,
                storage_media=block_media,
                fallback_to_dram_if_nof_unsupported=args.block_nof_fallback_dram,
                degrade_on_error=False,
                operation_timeout_s=10.0,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname=f"{host_ip}:{args.swa_worker_port}",
                protocol=args.protocol,
                device_name=args.device_name,
                ascend_device=0,
                global_segment_size=args.swa_worker_segment_bytes,
                storage_media=STORAGE_MEDIA_DRAM,
                degrade_on_error=False,
                operation_timeout_s=10.0,
            ),
        )
    )
    dual_degraded = DualMooncakeStorage(
        DualMooncakeConfig(
            pools=pools,
            block_options=MooncakeClientOptions(
                pool_name="block",
                local_hostname=f"{host_ip}:{args.block_worker_port + 1}",
                protocol=args.protocol,
                device_name=args.device_name,
                ascend_device=0,
                global_segment_size=args.block_worker_segment_bytes,
                storage_media=block_media,
                fallback_to_dram_if_nof_unsupported=args.block_nof_fallback_dram,
                degrade_on_error=True,
                operation_timeout_s=5.0,
                reconnect_backoff_s=10.0,
            ),
            swa_options=MooncakeClientOptions(
                pool_name="swa",
                local_hostname=f"{host_ip}:{args.swa_worker_port + 1}",
                protocol=args.protocol,
                device_name=args.device_name,
                ascend_device=0,
                global_segment_size=args.swa_worker_segment_bytes,
                storage_media=STORAGE_MEDIA_DRAM,
                degrade_on_error=True,
                operation_timeout_s=5.0,
                reconnect_backoff_s=10.0,
            ),
        )
    )

    try:
        dual_strict.connect_all()
        _stage1_crud_and_isolation(dual_strict, run_tag)

        if not args.skip_eviction:
            _stage2_eviction_and_quota(
                dual_strict,
                run_tag,
                swa_capacity_bytes=swa_segment_bytes,
                object_bytes=args.eviction_object_bytes,
                lease_wait_s=args.lease_wait_s,
            )
        else:
            print("[stage 2] SKIP (--skip-eviction)", flush=True)

        if not args.skip_fault_injection and managed:
            dual_degraded.connect_all()

            def _kill_swa() -> None:
                subprocess.run(
                    [
                        "bash",
                        str(_SCRIPTS_DIR / "stop_dual_pool.sh"),
                        "--run-dir",
                        args.run_dir,
                        "--only-swa-master",
                    ],
                    check=True,
                )

            def _restart_swa() -> None:
                subprocess.run(
                    [
                        "bash",
                        str(_SCRIPTS_DIR / "stop_dual_pool.sh"),
                        "--run-dir",
                        args.run_dir,
                        "--swa-only",
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        "bash",
                        str(_SCRIPTS_DIR / "start_dual_pool.sh"),
                        "--preset",
                        args.preset,
                        "--protocol",
                        args.protocol,
                        "--host-ip",
                        host_ip,
                        "--run-dir",
                        args.run_dir,
                        "--swa-only",
                    ],
                    check=True,
                )

            _stage3_master_disconnect_and_degrade(
                dual_strict,
                dual_degraded,
                run_tag,
                kill_swa_master=_kill_swa,
                restart_swa_master=_restart_swa,
            )
            _stage4_independent_shutdown(dual_degraded, run_tag)
        else:
            print(
                "[stage 3] SKIP (pass --manage-cluster to run automated SWA Master fault injection)",
                flush=True,
            )
            _stage4_independent_shutdown(dual_strict, run_tag)
    finally:
        dual_strict.close_all()
        dual_degraded.close_all()
        if managed:
            subprocess.run(
                [
                    "bash",
                    str(_SCRIPTS_DIR / "stop_dual_pool.sh"),
                    "--run-dir",
                    args.run_dir,
                ],
                check=False,
            )

    print("ALL DUAL-POOL SMOKE STAGES PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
