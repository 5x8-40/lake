#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Standalone DRAM segment holder mounting one DRAM segment to one Mooncake Master.

Keeps inference workers pure-client (``global_segment_size=0``) so worker
restarts never take down shared L2 replicas.
"""

from __future__ import annotations

import argparse
import os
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
    p.add_argument(
        "--close-timeout",
        type=float,
        default=0.5,
        help="Max seconds to wait for client.close() on shutdown before exiting cleanly.",
    )
    return p.parse_args(argv)


def _close_with_timeout(client: MooncakePoolClient, timeout_s: float) -> bool:
    """Run ``client.close()`` on a daemon thread so a hung C++ teardown never blocks exit."""
    done = threading.Event()

    def _do_close() -> None:
        try:
            client.close()
        finally:
            done.set()

    t = threading.Thread(target=_do_close, name="mooncake-holder-close", daemon=True)
    t.start()
    return done.wait(timeout=max(0.05, float(timeout_s)))


def main(argv: list[str] | None = None, *, _force_os_exit_on_hang: bool = False) -> int:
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
    received_signal: list[int] = []

    def _on_signal(signum: int, _frame: object) -> None:
        # Keep signal handler reentrant-safe (no stdio I/O inside signal frame).
        if not received_signal:
            received_signal.append(signum)
        stop_event.set()

    def _install_signal_handlers() -> None:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    _install_signal_handlers()

    client = MooncakePoolClient(cfg)
    client.connect()
    # Re-install handlers in case C++ Mooncake/TransferEngine setup overrode SIGTERM.
    _install_signal_handlers()

    print(
        f"[INFO] [{args.pool}] mounted DRAM segment ({args.segment_bytes} B) to "
        f"{args.master} via protocol={args.protocol}",
        flush=True,
    )
    if args.ready_file:
        ready_path = Path(args.ready_file)
        ready_path.parent.mkdir(parents=True, exist_ok=True)
        ready_path.write_text("ready\n", encoding="utf-8")

    close_finished = True
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=0.2)
    finally:
        if received_signal:
            print(
                f"[INFO] [{args.pool}] received signal {received_signal[0]}, shutting down",
                flush=True,
            )
        if args.ready_file:
            Path(args.ready_file).unlink(missing_ok=True)
        close_finished = _close_with_timeout(client, args.close_timeout)
        if close_finished:
            print(f"[INFO] [{args.pool}] segment holder exited cleanly", flush=True)
        else:
            print(
                f"[WARN] [{args.pool}] client.close() exceeded {args.close_timeout:.2f}s; exiting cleanly",
                flush=True,
            )
        sys.stdout.flush()
        sys.stderr.flush()

    if _force_os_exit_on_hang and (not close_finished or bool(received_signal)):
        # Avoid blocking in Py_FinalizeEx on lingering C++ Mooncake/TransferEngine threads.
        os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(_force_os_exit_on_hang=True))
