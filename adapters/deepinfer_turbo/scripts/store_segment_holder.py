#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Standalone DRAM segment holder mounting one DRAM segment to one Mooncake Master.

Keeps inference workers pure-client (``global_segment_size=0``) so worker
restarts never take down shared L2 replicas.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

_OVERLAY_ROOT = str(Path(__file__).resolve().parents[1] / "overlay")
if _OVERLAY_ROOT not in sys.path:
    sys.path.insert(0, _OVERLAY_ROOT)

from deepinfer_turbo.kv_cache.transfer.backends.mooncake_dual_pool import (  # noqa: E402
    ALLOWED_PROTOCOLS,
    MooncakePoolClient,
    MooncakeTenantConfig,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mount one DRAM segment to a single Mooncake Master."
    )
    p.add_argument("--pool", required=True, choices=("block", "swa"))
    p.add_argument("--master", required=True, help="Target mooncake_master host:port")
    p.add_argument("--local-hostname", required=True, help="Local TE endpoint ip:port")
    p.add_argument("--metadata-server", default="P2PHANDSHAKE")
    p.add_argument("--segment-bytes", type=int, required=True)
    p.add_argument("--local-buffer-bytes", type=int, default=64 << 20)
    p.add_argument("--protocol", default="tcp", choices=sorted(ALLOWED_PROTOCOLS))
    p.add_argument("--device-name", default="")
    p.add_argument("--ascend-device", type=int, default=0)
    p.add_argument("--ready-file", default="")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.segment_bytes <= 0:
        print("[ERROR] --segment-bytes must be > 0", file=sys.stderr)
        return 2
    if args.local_buffer_bytes <= 0:
        print("[ERROR] --local-buffer-bytes must be > 0", file=sys.stderr)
        return 2

    cfg = MooncakeTenantConfig(
        tenant=args.pool,
        master_server_address=args.master,
        metadata_server=args.metadata_server,
        protocol=args.protocol,
        local_hostname=args.local_hostname,
        device_name=args.device_name,
        global_segment_size=args.segment_bytes,
        local_buffer_size=args.local_buffer_bytes,
        ascend_device=args.ascend_device,
    )

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: object) -> None:
        print(f"[INFO] [{args.pool}] received signal {signum}, shutting down", flush=True)
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    client = MooncakePoolClient(cfg)
    client.connect()
    print(
        f"[INFO] [{args.pool}] mounted DRAM segment ({args.segment_bytes} B) to "
        f"{args.master} via protocol={args.protocol}",
        flush=True,
    )
    if args.ready_file:
        ready_path = Path(args.ready_file)
        ready_path.parent.mkdir(parents=True, exist_ok=True)
        ready_path.write_text("ready\n", encoding="utf-8")

    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    finally:
        client.close()
        if args.ready_file:
            Path(args.ready_file).unlink(missing_ok=True)
        print(f"[INFO] [{args.pool}] segment holder exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
