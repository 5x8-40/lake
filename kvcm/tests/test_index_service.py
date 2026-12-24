"""Real TCP/HTTP and ZMQ. No engine, Master or fixed ports required."""

import hashlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import msgspec
import pytest
import zmq

from kvcm.api.events import EventPublisher
from kvcm.engines.vllm.keys import TokenBlockChain
from kvcm.index.config import StaleView
from kvcm.index_service import Replica, Settings
from kvcm.ops.types import InstanceId, Prefix


def wait_until(predicate):
    end = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < end, "timed out waiting for index"
        threading.Event().wait(0.01)


def request(replica, path="/status", data=None, code=200):
    conn = http.client.HTTPConnection("127.0.0.1", replica.http.server_port, timeout=2)
    try:
        if data is None:
            conn.request("GET", path)
        else:
            conn.request(
                "POST", path, json.dumps(data), {"Content-Type": "application/json"}
            )
        reply = conn.getresponse()
        result = json.loads(reply.read())
        assert reply.status == code, result
        return result
    finally:
        conn.close()


class Publisher:
    def __init__(self):
        # XPUB exposes subscription acknowledgements, avoiding slow-joiner sleeps.
        self.socket: zmq.Socket = zmq.Context.instance().socket(zmq.XPUB)
        self.socket.setsockopt(zmq.XPUB_VERBOSE, 1)
        port: int = self.socket.bind_to_random_port("tcp://127.0.0.1")
        self.endpoint = f"tcp://127.0.0.1:{port}"
        self.seq = 0

    def subscribed(self):
        assert self.socket.poll(5000)
        assert self.socket.recv() == b"\1"

    def publish(self, payload):
        self.seq += 1
        self.socket.send_multipart(
            [b"", self.seq.to_bytes(8, "big"), msgspec.msgpack.encode(payload)]
        )

    def shutdown(self):
        self.socket.close(linger=0)


def test_example_layout(tmp_path):
    path = Path(__file__).resolve().parents[1] / "scripts/index.example.json"
    default = Settings.load(path).layout
    assert default.hash_seed == "vllm-none-hash" and default.with_pcp is False
    config = json.loads(path.read_bytes())
    override = tmp_path / "legacy.json"
    config["layout"].update(hash_seed="0", with_pcp=True)
    override.write_text(json.dumps(config))
    legacy = Settings.load(override).layout
    assert legacy.hash_seed == "0" and legacy.with_pcp is True
    assert default.layout_id != legacy.layout_id
    config["layout"]["hash_seed"] = 0
    override.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="hash_seed"):
        Settings.load(override)


def test_two_replicas(tmp_path):
    rows: dict[str, dict] = {}
    calls = []

    class Admin(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            assert url.path == "/batch_query_keys" and len(self.requestline) <= 8192
            keys = parse_qs(url.query)["keys"][0].split(",")
            calls.append(keys)
            raw = json.dumps(
                {"success": True, "data": {k: rows[k] for k in keys}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    admin = ThreadingHTTPServer(("127.0.0.1", 0), Admin)
    master, ready = Publisher(), Publisher()
    members = [
        {
            "instance_id": str(i),
            "slot": i,
            "generation": "1",
            "endpoints": [f"{i}:0", f"{i}:1"],
        }
        for i in range(8)
    ]
    config: dict[str, Any] = {
        "layout": {
            "pool_id": "p",
            "model_name": "model",
            "revision": "v1",
            "tp_size": 2,
            "block_size": 2,
        },
        "table": {"capacity": 1024, "ttl_ms": 1500, "negative_ttl_ms": 200},
        "directory": {
            "master_epoch": "m",
            "directory_epoch": "d",
            "instances": members,
        },
        "limits": {
            "keys_per_s": 200,
            "gets_per_s": 40,
            "bytes_per_s": 1000000,
            "inflight": 4,
            "response_bytes": 65536,
        },
        "admin_url": f"http://127.0.0.1:{admin.server_port}",
        "master_pub": master.endpoint,
        "backend_id": "master",
        "ready_pubs": {"0": ready.endpoint},
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(config))
    replicas = [Replica(Settings.load(path), ("127.0.0.1", 0)) for _ in range(2)]
    threads = [threading.Thread(target=admin.serve_forever)]
    threads.extend(threading.Thread(target=r.serve, args=(path,)) for r in replicas)
    for thread in threads:
        thread.start()
    try:
        for r in replicas:
            master.subscribed()
            ready.subscribed()
            assert request(r, "/live") == {"live": True} and request(r, "/ready") == {
                "ready": True
            }
        layout = replicas[0].config.layout
        tokens = [1, 2, 3, 4, 5, 6]
        digests = layout.hash_chain(tokens)
        base = {
            "decision_id": "req",
            "layout_id": layout.layout_id,
            "candidates": [
                {"instance_id": str(i), "generation": "1"} for i in range(8)
            ],
        }
        by_tokens = {**base, "token_ids": [*tokens, 7]}
        by_hash = {**base, "seq_hashes": [d.hex() for d in digests]}

        def query(r):
            return request(r, "/query_by_hash", by_hash)

        a, b = replicas
        assert query(a)["pool_prefix_tokens"] == 0 and not calls
        for valid in ([], [0, 2**31 - 1]):
            reply = request(a, "/query", {**base, "token_ids": valid})
            assert reply["pool_prefix_tokens"] == 0
            if not valid:
                assert all(not c["ranges"] for c in reply["candidates"])
        for token in (True, False, -1, 2**31, 1.0, "1", None):
            invalid = {**base, "token_ids": [0, 1, token]}
            # Type errors fail at JSON decode; bounds fail after decision_id is read.
            assert request(a, "/query", invalid, 400) == {
                "error": {"code": "INVALID_ARGUMENT"},
                "decision_id": "req" if type(token) is int else "",
                "layout_id": layout.layout_id,
            }
        oversized = {**base, "token_ids": [0] * 2049 + [-1]}
        assert request(a, "/query", oversized, 413)["error"]["code"] == "SIZE_LIMIT"
        long_tokens = {**base, "token_ids": list(range(1024)), "include_ranges": False}
        with (
            patch("kvcm.engines.vllm.keys.hashlib", wraps=hashlib) as hasher,
            patch.object(a.http, "sample") as sampled,
        ):
            short = request(a, "/query", long_tokens)
            assert short["pool_prefix_tokens"] == 0
            assert hasher.sha256.call_count == 9  # root + first batch, not 512 blocks
        assert sampled.call_args.args[1] == layout.hash_chain([0, 1])
        for endpoint, bad_tail in (
            ("/query", {**long_tokens, "token_ids": [*range(1024), -1]}),
            ("/query_by_hash", {**base, "seq_hashes": ["0" * 64, "bad"]}),
        ):
            response = request(a, endpoint, {**bad_tail, "include_ranges": False}, 400)
            assert response["error"]["code"] == "INVALID_ARGUMENT"
        for full in (True, False):
            with patch.object(a.table, "query", side_effect=StaleView):
                response = request(
                    a, "/query", {**by_tokens, "include_ranges": full}, 503
                )
                assert response["error"]["code"] == "STALE_VIEW"
        for field, bad, code, reason in (
            ("layout_id", "other", 409, "LAYOUT_MISMATCH"),
            ("seq_hashes", ["0" * 16], 400, "INVALID_ARGUMENT"),
            ("seq_hashes", ["a" * 64] * 1025, 413, "SIZE_LIMIT"),
            ("candidates", [], 400, "INVALID_ARGUMENT"),
            ("include_ranges", 0, 400, "INVALID_ARGUMENT"),
        ):
            assert (
                request(a, "/query_by_hash", {**by_hash, field: bad}, code)["error"][
                    "code"
                ]
                == reason
            )

        def location(i, r):
            return {"ok": True, "values": [{"transport_endpoint_": f"{i}:{r}"}]}

        def emit(kind, keys):
            master.publish(
                [
                    1,
                    [
                        {
                            "event_type": kind,
                            "tenant_id": "default",
                            "backend_id": "master",
                            "object_key": k,
                            "seq_hashes": [],
                        }
                        for k in keys
                    ],
                    0,
                ]
            )

        for j, d in enumerate(digests):
            for rank in range(2):
                rows[layout.physical_key(d, rank)] = location(int(j == rank == 1), rank)
        emit("stored", list(rows))
        wait_until(lambda: all(query(r)["pool_prefix_tokens"] == 6 for r in replicas))
        for r in replicas:
            result = query(r)
            assert result == request(r, "/query", by_tokens)
            assert (
                result["decision_id"] == "req"
                and result["layout_id"] == layout.layout_id
            )
            c = result["candidates"]
            assert len(c) == 8 and c[0]["local_prefix_tokens"] == 2
            assert all(x["fillable_prefix_tokens"] == 6 for x in c)
            assert [x["remote"] for x in c[0]["ranges"]] == ["0x0", "0x2", "0x0"]
            assert (
                c[7]["ranges"][0]["remote"] == "0x3" and c[7]["ranges"][0]["end"] == 3
            )
        assert len(calls) == 2  # reads don't consult Admin
        key = layout.physical_key(digests[1], 1)
        emit("removed", [key])
        wait_until(lambda: all(query(r)["pool_prefix_tokens"] == 2 for r in replicas))
        full_result = query(a)
        assert full_result["candidates"][0]["ranges"][-1]["start"] == 2
        for endpoint, body in (("/query", by_tokens), ("/query_by_hash", by_hash)):
            assert request(a, endpoint, {**body, "include_ranges": True}) == full_result
            assert request(a, endpoint, {**body, "include_ranges": False}) == {
                **full_result,
                "candidates": [{**c, "ranges": []} for c in full_result["candidates"]],
            }

        # Use the production EventPublisher with wire-compatible vLLM stand-ins.
        pub = EventPublisher(
            {"0": ready.endpoint},
            block_size=2,
            hash_algo="sha256",
            chain_fn=lambda ids, size, _: TokenBlockChain(
                tuple(digests), None, ids, size
            ),
            events_fn=lambda: (
                lambda **kw: {"type": "BlockStored", **kw},
                lambda ts, events, data_parallel_rank: [ts, events, data_parallel_rank],
                "CPU",
                None,
            ),
            convert_fn=lambda d: (
                int.from_bytes(d[-8:], "big") if isinstance(d, bytes) else d
            ),
            publisher_factory=lambda _: ready,
        )
        rows[key] = {
            "ok": True,
            "values": [],
            "disk_values": [{}],
            "local_disk_values": [{}],
            "nof_values": [{"transport_endpoint_": "storage"}],
        }
        pub.publish_block_stored(Prefix("model", tuple(tokens)), InstanceId("0"))
        wait_until(
            lambda: all(
                query(r)["candidates"][0]["ranges"][1]["media_only"] == "0x2"
                for r in replicas
            )
        )
        masks = query(a)["candidates"][0]["ranges"][1]
        assert masks["disk"] == masks["local_disk"] == masks["nof"] == "0x2"
        rows[key] = location(0, 1)
        pub.publish_block_stored(Prefix("model", tuple(tokens)), InstanceId("0"))
        wait_until(
            lambda: all(
                query(r)["candidates"][0]["local_prefix_tokens"] == 6 for r in replicas
            )
        )
        members[0]["generation"] = "2"
        config["directory"]["directory_epoch"] = "d2"
        config["sample_every"] = 1
        path.write_text(json.dumps(config))
        a.reload.set()
        wait_until(
            lambda: request(a)["directory_epoch"] == "d2" and request(a)["ready"]
        )
        assert query(a)["candidates"][0]["status"] == "generation_mismatch"
        assert query(b)["pool_prefix_tokens"] == 6
        # No Master event after reload: sampled request alone drives Q2 on A.
        wait_until(lambda: request(a)["keys"] >= 24 and not request(a)["inflight"])
        assert query(a)["pool_prefix_tokens"] == 6

        # An observation expiring during the scan may give STALE_VIEW once.
        def expired():
            try:
                return (
                    b.table.query(layout.layout_id, digests, [("0", "1")])[
                        "pool_prefix_tokens"
                    ]
                    == 0
                )
            except StaleView:
                return False

        wait_until(expired)
        assert query(b)["pool_prefix_tokens"] == 0
        assert request(b)["ready_hints"] == 6
    finally:
        for replica in replicas:
            replica.stop.set()
        admin.shutdown()
        admin.server_close()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        master.shutdown()
        ready.shutdown()
