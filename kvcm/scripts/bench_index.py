"""Linux synthetic benchmark: python -m scripts.bench_index --entries 1000000."""

import argparse
import http.client
import json
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import msgspec

from kvcm.api.index_http import Request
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


def tokens(branch: int, blocks: int, block_size: int) -> list[int]:
    """Each pair of prompts shares the first half, then diverges."""
    ids = list(range(block_size)) * blocks
    ids[0] = branch // 2
    ids[(blocks // 2) * block_size] = branch
    return ids


def percentiles(samples: list[int]) -> dict[str, float]:
    samples.sort()
    return {
        f"p{p}": round(samples[math.ceil(len(samples) * p / 100) - 1] / 1e6, 3)
        for p in (50, 95, 99)
    }


def run(
    entries: int,
    blocks: int,
    requests: int,
    clients: int,
    slices: int,
    hit_blocks: int,
    full_only: bool,
) -> None:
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
    inserted = complete = 0
    while inserted < entries:
        chain = layout.hash_chain(tokens(complete, blocks, layout.block_size))
        first = blocks // 2 if complete % 2 else 0
        end = min(blocks, first + entries - inserted)
        for j in range(first, end):
            d = chain[j]
            for r in range(slices):
                ticket = table.touch_unknown(key, d, r, 1)
                # Rotate sources by depth so ranges do not collapse into one.
                if not table.apply_slice_snapshot(
                    key, d, r, ticket, snapshots[(j + r) % 8][r]
                ):
                    raise RuntimeError("unexpected stale write")
        inserted += end - first
        if end == blocks:
            complete += 1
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
    # Precompute identical inputs outside the timed region for every path/version.
    cases = []
    pairs = (complete + 1) // 2
    for pair in random.Random(42).sample(range(pairs), min(32, pairs)):
        for branch in range(2 * pair, min(2 * pair + 2, complete)):
            ids = tokens(branch, blocks, layout.block_size)
            if hit_blocks < blocks:
                ids[(hit_blocks + 1) * layout.block_size - 1] += 1
            cases.append((ids, layout.hash_chain(ids)))

    def measure(
        worker: int, path: str, bodies: list[bytes], options: dict[str, Any]
    ) -> list[int]:
        conn = http.client.HTTPConnection(
            "127.0.0.1", replica.http.server_port, timeout=10
        )
        rng = random.Random(worker)
        samples = []
        try:
            for it in range(requests + 50):
                pos = rng.randrange(len(cases))
                if path != "Query":
                    before = time.perf_counter_ns()
                    conn.request(
                        "POST",
                        path,
                        bodies[pos],
                        {"Content-Type": "application/json"},
                    )
                    response = conn.getresponse()
                    data = response.read()
                    elapsed = time.perf_counter_ns() - before
                    assert response.status == 200
                    result = msgspec.json.decode(data)
                else:
                    before = time.perf_counter_ns()
                    result = table.query(key, cases[pos][1], targets, **options)
                    elapsed = time.perf_counter_ns() - before
                assert result["pool_prefix_tokens"] == hit_blocks * layout.block_size
                assert bool(result["candidates"][0]["ranges"]) == (not options)
                if it >= 50:
                    samples.append(elapsed)
        finally:
            conn.close()
        return samples

    def profile(
        path: str, bodies: list[bytes], options: dict[str, Any]
    ) -> dict[str, float]:
        """Single-thread stage medians, separate from concurrent latency."""
        timings: dict[str, list[int]] = {
            "decode": [],
            "prepare_and_query": [],
            "encode": [],
            "kernel_only": [],
        }
        for i in range(200):
            pos = i % len(bodies)
            body = bodies[pos]
            t0 = time.perf_counter_ns()
            req = msgspec.json.decode(body, type=Request)
            t1 = time.perf_counter_ns()
            code, result = replica.http.query(path, req)
            t2 = time.perf_counter_ns()
            msgspec.json.encode(result)
            t3 = time.perf_counter_ns()
            # Independent replay on precomputed hashes, not an additive stage.
            table.query(key, cases[pos][1], targets, **options)
            t4 = time.perf_counter_ns()
            assert code == 200
            if i >= 20:
                for times, elapsed in zip(
                    timings.values(), (t1 - t0, t2 - t1, t3 - t2, t4 - t3)
                ):
                    times.append(elapsed)
        return {k: percentiles(v)["p50"] for k, v in timings.items()}

    replica.ready = True
    server = threading.Thread(target=replica.http.serve_forever)
    server.start()
    try:
        with ThreadPoolExecutor(clients) as pool:
            for full in [True] if full_only else [True, False]:
                # Omit the optional parameter to benchmark an unmodified older service.
                options = {} if full else {"include_ranges": False}
                for path in ("Query", "/query_by_hash", "/query"):
                    bodies = []
                    info: dict[str, Any] = {
                        "path": path,
                        "blocks": blocks,
                        "hit_blocks": hit_blocks,
                        "include_ranges": full,
                        "candidates": 8,
                        "clients": clients,
                        "samples": clients * requests,
                    }
                    if path != "Query":
                        for ids, seq in cases:
                            payload = (
                                {"token_ids": ids}
                                if path == "/query"
                                else {"seq_hashes": [d.hex() for d in seq]}
                            )
                            bodies.append(
                                msgspec.json.encode({**base, **options, **payload})
                            )
                        info["serial_p50_ms"] = profile(path, bodies, options)
                    futures = [
                        pool.submit(measure, i, path, bodies, options)
                        for i in range(clients)
                    ]
                    info["ms"] = percentiles([t for f in futures for t in f.result()])
                    print(json.dumps(info), flush=True)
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
    parser.add_argument(
        "--hit-blocks", type=int, help="diverge after k matching blocks"
    )
    parser.add_argument(
        "--full-only", action="store_true", help="also works against pre-cursor code"
    )
    args = parser.parse_args()
    if args.hit_blocks is None:
        args.hit_blocks = args.blocks
    if (
        min(args.blocks, args.requests, args.clients, args.slices) <= 0
        or not 0 <= args.hit_blocks <= args.blocks
        or args.blocks > min(1024, args.entries)
        or args.clients > 128
        or args.slices > 64
    ):
        parser.error("invalid size or concurrency")
    run(**vars(args))
