"""Linux synthetic benchmark: python -m scripts.bench_index --entries 1000000."""

import argparse
import hashlib
import http.client
import json
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import msgspec

from kvcm.engines.vllm.keys import IndexLayout
from kvcm.index.budget import Limits
from kvcm.index.config import Snapshot, TableConfig, monotonic_ms
from kvcm.index.directory import Directory
from kvcm.index_service import Replica, Settings
from kvcm.instances import IndexInstance


def rss() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("Linux VmRSS unavailable")


def digest(i: int) -> bytes:
    return hashlib.sha256(i.to_bytes(8, "big")).digest()


def percentiles(samples: list[int]) -> dict[str, float]:
    samples.sort()
    return {
        f"p{p}": round(samples[math.ceil(len(samples) * p / 100) - 1] / 1e6, 3)
        for p in (50, 95, 99)
    }


def run(entries: int, blocks: int, requests: int, clients: int, slices: int) -> None:
    layout = IndexLayout("bench", "full", "v1", 128, slices)
    members = tuple(
        IndexInstance(str(i), "1", i, tuple(f"{i}:{r}" for r in range(slices)))
        for i in range(8)
    )
    # Same server and status counters as the service, no external traffic or subscriptions.
    replica = Replica(
        Settings(
            layout,
            TableConfig(max(2048, entries * 2), 3600000, 1000),
            Limits(1000, 100, 1000000, 4, 65536),
            Directory("1", "1", members),
            "http://127.0.0.1",
            "tcp://127.0.0.1:1",
            "bench",
            {},
        ),
        ("127.0.0.1", 0),
    )
    table = replica.table
    key = layout.layout_id
    start = rss()
    snapshots = [
        [Snapshot(monotonic_ms(), (ep,)) for ep in inst.endpoints] for inst in members
    ]
    for i in range(entries):
        d = digest(i)
        for r in range(slices):
            ticket = table.touch_unknown(key, d, r, 1)
            # All slices exist. Change the source every block to avoid trivial range merging.
            if not table.apply_slice_snapshot(
                key, d, r, ticket, snapshots[(i + r) % 8][r]
            ):
                raise RuntimeError("unexpected stale write")
    used = rss()
    assert table.stats()["entries"] == entries
    print(
        json.dumps(
            {
                "entries": entries,
                "slices": slices,
                "base_MiB": round(start / 2**20, 2),
                "resident_MiB": round(used / 2**20, 2),
                "delta_bytes_per_entry": round((used - start) / entries, 2),
            }
        ),
        flush=True,
    )
    targets = [(m.instance_id, m.generation) for m in members]
    base = {
        "decision_id": "bench",
        "layout_id": key,
        "candidates": [{"instance_id": i, "generation": g} for i, g in targets],
    }
    replica.ready = True
    server = threading.Thread(target=replica.http.serve_forever)
    server.start()

    def measure(worker: int, http_mode: bool) -> list[int]:
        conn = http.client.HTTPConnection(
            "127.0.0.1", replica.http.server_port, timeout=10
        )
        rng = random.Random(worker)
        samples = []
        try:
            for it in range(requests + 50):
                pos = rng.randrange(entries - blocks + 1)
                seq = [digest(i) for i in range(pos, pos + blocks)]
                if http_mode:
                    body = msgspec.json.encode(
                        {**base, "seq_hashes": [d.hex() for d in seq]}
                    )
                    before = time.perf_counter_ns()
                    conn.request(
                        "POST",
                        "/query_by_hash",
                        body,
                        {"Content-Type": "application/json"},
                    )
                    response = conn.getresponse()
                    data = response.read()
                    elapsed = time.perf_counter_ns() - before
                    assert response.status == 200
                    result = msgspec.json.decode(data)
                else:
                    before = time.perf_counter_ns()
                    result = table.query(key, seq, targets)
                    elapsed = time.perf_counter_ns() - before
                assert result["pool_prefix_tokens"] == blocks * 128
                if it >= 50:
                    samples.append(elapsed)
        finally:
            conn.close()
        return samples

    try:
        with ThreadPoolExecutor(clients) as pool:
            for http_mode in (False, True):
                runs = list(pool.map(measure, range(clients), [http_mode] * clients))
                print(
                    json.dumps(
                        {
                            "path": "HTTP" if http_mode else "Query",
                            "blocks": blocks,
                            "candidates": 8,
                            "clients": clients,
                            "samples": clients * requests,
                            "ms": percentiles([t for run in runs for t in run]),
                        }
                    ),
                    flush=True,
                )
    finally:
        replica.http.shutdown()
        replica.http.server_close()
        server.join()
        replica.reconcile.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=100000)
    parser.add_argument("--blocks", type=int, default=32)
    parser.add_argument(
        "--requests", type=int, default=1000, help="per client, per path"
    )
    parser.add_argument("--clients", type=int, default=1)
    parser.add_argument("--slices", type=int, default=8)
    args = parser.parse_args()
    if (
        min(vars(args).values()) <= 0
        or args.blocks > min(1024, args.entries)
        or args.clients > 128
        or args.slices > 64
    ):
        parser.error("invalid size or concurrency")
    run(**vars(args))
