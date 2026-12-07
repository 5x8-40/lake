#!/usr/bin/env python3
"""DeepInfer 单池 DRAM Store Service 进程（仅向单个指定 Master 挂载 DRAM segment）。

相比直接依赖特定版本 ``mooncake_store_service`` CLI，本脚本复用
``kvcm.backends.mooncake.client.StoreClient.connect/close`` 在统一接口下兼容
stock Mooncake（``rdma``/``tcp``）与 Ascend NPU wheel（``ascend``，A2/A5）。

说明：
- 目标数据面为 RDMA/DMA（RoCE/IB/Ascend HIXL），``tcp`` 仅作冒烟或无 RDMA 时的退化基线。
- 本进程是**独立存储服务侧**（``global_segment_size > 0``），负责向单个池提供
  独立常驻 DRAM 容量；推理 worker 侧默认使用 ``global_segment_size=0`` 纯客户端接入
  （也允许按需配置 ``global_segment_size >= 0``，但须确保本地内存富余、接受 worker 退出
  时本机副本失效、且 block/SWA 两池 segment 隔离）。
- 当主 KV 池使用 NoF SSD 模式（``BLOCK_SEGMENT_TYPE=nof_ssd``）时，无需为 block 池启动
  本 DRAM Store Service，而是通过 ``MasterService::MountNoFSegment``
  （``python3 -m mooncake.mooncake_ssd_register``）将 SPDK NVMe-oF 目标注册到 block Master。
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

_KVCM_ROOT = str(Path(__file__).resolve().parents[4])
if _KVCM_ROOT not in sys.path:
    sys.path.insert(0, _KVCM_ROOT)


def _configure_ascend_env(
    *,
    protocol: str,
    ascend_device: str,
    ascend_base_port: str,
    hccl_port_range: str,
) -> int:
    if protocol != "ascend":
        return 0
    if ascend_device:
        os.environ["ASCEND_RT_VISIBLE_DEVICES"] = ascend_device
        phys_dev = ascend_device.split(",")[0].strip()
        if phys_dev:
            from kvcm.backends.mooncake.client import load_ascend_local_comm_res

            # 按本进程目标卡覆写 ASCEND_LOCAL_COMM_RES，避免继承父进程其他卡的 UB 端点配置。
            load_ascend_local_comm_res(phys_dev, overwrite=True)
    if ascend_base_port:
        os.environ["ASCEND_BASE_PORT"] = ascend_base_port
    if hccl_port_range:
        os.environ["HCCL_NPU_SOCKET_PORT_RANGE"] = hccl_port_range
    # 设置 ASCEND_RT_VISIBLE_DEVICES 后，进程内逻辑设备号为 0。
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mount one DRAM segment to a single DeepInfer Mooncake Master."
    )
    p.add_argument("--pool", required=True, choices=("block", "swa"), help="Target pool name")
    p.add_argument("--master", required=True, help="Target mooncake_master host:port")
    p.add_argument("--local-hostname", required=True, help="Local TE endpoint ip:port")
    p.add_argument(
        "--metadata-server",
        default="P2PHANDSHAKE",
        help="Transfer Engine metadata server (default: P2PHANDSHAKE)",
    )
    p.add_argument(
        "--segment-bytes",
        type=int,
        required=True,
        help="DRAM segment capacity contributed to this pool (bytes, > 0)",
    )
    p.add_argument(
        "--local-buffer-bytes",
        type=int,
        default=64 * 1024 * 1024,
        help="Local Transfer Engine buffer size (bytes, default: 64 MiB)",
    )
    p.add_argument(
        "--protocol",
        default="tcp",
        choices=("tcp", "rdma", "ascend", "efa", "cxi", "cxl", "nvlink"),
        help="Transfer Engine protocol (default: tcp)",
    )
    p.add_argument("--device-name", default="", help="RDMA/HCA device name(s)")
    p.add_argument(
        "--ascend-device",
        default="",
        help="Physical NPU id for protocol=ascend (sets ASCEND_RT_VISIBLE_DEVICES)",
    )
    p.add_argument(
        "--ascend-base-port",
        default="",
        help="Optional ASCEND_BASE_PORT to avoid multi-process conflicts on A2/A5",
    )
    p.add_argument(
        "--hccl-port-range",
        default="",
        help="Optional HCCL_NPU_SOCKET_PORT_RANGE (e.g. 26100-26134) for Ascend",
    )
    p.add_argument(
        "--ready-file",
        default="",
        help="Optional path written once segment mount succeeds",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.segment_bytes <= 0:
        print("ERROR: --segment-bytes must be > 0", file=sys.stderr)
        return 2
    if args.local_buffer_bytes <= 0:
        print("ERROR: --local-buffer-bytes must be > 0", file=sys.stderr)
        return 2

    logical_dev = _configure_ascend_env(
        protocol=args.protocol,
        ascend_device=args.ascend_device,
        ascend_base_port=args.ascend_base_port,
        hccl_port_range=args.hccl_port_range,
    )

    from kvcm.backends.mooncake.client import StoreClient

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: object) -> None:
        print(
            f"[store-holder:{args.pool}] received signal {signum}, shutting down...",
            flush=True,
        )
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    client = StoreClient()
    print(
        f"[store-holder:{args.pool}] mounting segment={args.local_hostname} "
        f"bytes={args.segment_bytes} master={args.master} "
        f"metadata={args.metadata_server} protocol={args.protocol}",
        flush=True,
    )
    client.connect(
        local_hostname=args.local_hostname,
        master_server_address=args.master,
        metadata_server=args.metadata_server,
        global_segment_size=args.segment_bytes,
        local_buffer_size=args.local_buffer_bytes,
        protocol=args.protocol,
        device_name=args.device_name,
        ascend_device=logical_dev,
    )

    if args.ready_file:
        Path(args.ready_file).write_text(f"{args.local_hostname}\n", encoding="utf-8")

    print(f"[store-holder:{args.pool}] READY ({args.local_hostname})", flush=True)
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    finally:
        try:
            client.close()
        except Exception as exc:
            print(
                f"[store-holder:{args.pool}] close warning: {exc}",
                file=sys.stderr,
                flush=True,
            )
        if args.ready_file:
            try:
                Path(args.ready_file).unlink(missing_ok=True)
            except OSError:
                pass
    print(f"[store-holder:{args.pool}] exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
