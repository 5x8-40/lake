"""Checks of post1 wire semantics, resource limits, and response races."""

import json
import threading
from dataclasses import replace

import msgspec
import pytest

from kvcm.backends.mooncake.admin_main import AdminMainError, MainlineAdmin
from kvcm.engines.vllm.keys import IndexLayout
from kvcm.index.budget import Budget, Limits
from kvcm.index.config import TableConfig
from kvcm.index.directory import Directory
from kvcm.index.events import EventStream
from kvcm.index.reconcile import Reconciler
from kvcm.index.table import IndexTable
from kvcm.instances import IndexInstance

LIMITS = Limits(20, 4, 40000, 2, 10000)


def test_per_replica_budget():
    now = [0.0]
    b = Budget(LIMITS, lambda: now[0])
    assert b.reserve(9, 500)
    assert not b.reserve(1, 1)  # concurrency
    b.finish(None)
    assert not b.reserve(1, 1)  # response reservation
    now[0] = 0.1
    assert not b.reserve(3, 1)  # keys
    assert b.reserve(2, 1)
    b.finish(100)
    now[0] = 0.2
    assert not b.reserve(1, 1)  # GETs
    now[0] = 1.2
    assert b.reserve(10, 1)
    assert b.charged_bytes == 10501 + 101 + 10002
    with pytest.raises(ValueError):
        replace(LIMITS, inflight=1)


@pytest.mark.parametrize("processes", [4, 8])
def test_processes_share_pool_limits(processes):
    limits = Limits(800, 80, 800000, 8, 65536, replicas=processes)
    budget = Budget(limits)
    assert budget.max_inflight * processes == 8
    assert tuple(r * processes for r in budget.rates) == (800, 80, 800000)
    with pytest.raises(ValueError):
        replace(limits, inflight=processes - 1)
    with pytest.raises(ValueError):
        replace(limits, replicas=9, inflight=9)


def test_admin_boundaries():
    admin = MainlineAdmin("http://test")
    key = "@" + "a" * (8192 - admin.request_line_len([]) - 3)
    assert admin.request_line_len([key]) == 8192
    assert list(admin.batches([key, "b"])) == [[key], ["b"]]
    for bad in (key + "a", "a,b"):
        with pytest.raises(AdminMainError):
            list(admin.batches([bad]))


def test_partial_batch():
    def fetch(_):
        return json.dumps(
            {
                "success": True,
                "data": {
                    "hot": {"ok": True, "values": [{"transport_endpoint_": "a"}]},
                    "bad": {"ok": True, "values": [{}]},
                    "conflict": {
                        "ok": False,
                        "error": "OBJECT_NOT_FOUND",
                        "values": [{}],
                    },
                    "missing": {"ok": False, "error": "OBJECT_NOT_FOUND"},
                    "pending": {"ok": False, "error": "REPLICA_IS_NOT_READY"},
                },
            }
        )

    client = MainlineAdmin("http://test", fetcher=fetch)
    results, _ = client.index_batch(
        ["hot", "bad", "conflict", "missing", "pending", "none"], 4096
    )
    assert results["hot"].memory[0].transport_endpoint == "a"
    assert results["missing"].error == "OBJECT_NOT_FOUND"
    assert results["pending"].error == "REPLICA_IS_NOT_READY"
    assert results["bad"].error == results["conflict"].error == "INVALID_RESULT"
    assert "none" not in results
    with pytest.raises(AdminMainError):
        client.index_batch(["hot"], 1)


@pytest.fixture
def table():
    layout = IndexLayout("pool", "model", "rev", 2, 1)
    return IndexTable(
        layout,
        Directory("1", "1", (IndexInstance("i", "1", 0, ("a",)),)),
        TableConfig(16, 10000, 100, 1),
    )


def test_event_gap_and_ready_validation(table):
    r = Reconciler(table, MainlineAdmin("http://test"), LIMITS)
    stream = EventStream(r, "backend")
    key = table.layout.physical_key(bytes(32), 0)

    def deliver(seq, tenant="default"):
        event = {
            "tenant_id": tenant,
            "event_type": "stored",
            "backend_id": "backend",
            "object_key": key,
        }
        stream.consume(
            [b"", seq.to_bytes(8, "big"), msgspec.msgpack.encode([0, [event], 0])]
        )

    deliver(10, "other")
    assert not r.q1
    deliver(11)
    deliver(11)
    assert len(r.q1) == 1 and r.metrics["stored"] == 1
    deliver(13)
    assert table.view_id == 2 and r.metrics["master_gaps"] == 1
    stream.consume([b"", bytes(8), b"bad"])
    assert table.view_id == 3 and not r.q1
    ready = EventStream(r, "backend", ready=True)
    event = {
        "type": "BlockStored",
        "medium": "CPU",
        "block_size": 2,
        "token_ids": [1, 2],
        "block_hashes": [0],
        "kv_cache_spec_kind": "full_attention",
        "group_idx": 0,
    }
    ready.consume([b"", bytes(8), msgspec.msgpack.encode([0, [event], 0])])
    assert not r.q2
    r.close()


def test_timeout_keeps_worker_charged(table):
    now = [1000]
    table.clock = lambda: now[0]
    key = table.layout.physical_key(bytes(32), 0)
    release = threading.Event()

    def fetch(_):
        assert release.wait(5)
        return json.dumps(
            {
                "success": True,
                "data": {key: {"ok": True, "values": [{"transport_endpoint_": "a"}]}},
            }
        )

    r = Reconciler(table, MainlineAdmin("http://test", fetcher=fetch), LIMITS)
    try:
        r.stored((bytes(32), 0))
        r.hint(bytes(32), ready=True)
        assert len(r.q2) == 1 and not r.q1
        r.tick()
        now[0] += LIMITS.timeout_ms
        r.tick()
        assert r.budget.inflight == 1 and r.metrics["timeouts"] == 1
        release.set()
        r.batches[0].future.result(2)
        r.tick()
        assert r.budget.inflight == 0
        assert (
            table.query(table.layout.layout_id, [bytes(32)], [("i", "1")])[
                "pool_prefix_tokens"
            ]
            == 0
        )
    finally:
        release.set()
        r.close()
