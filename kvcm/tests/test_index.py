"""D8c core contracts, independent of network, inference engine and wall time."""

import hashlib
import pickle
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import permutations

import pytest

from kvcm.engines.vllm.keys import IndexLayout
from kvcm.index.config import (
    DISK,
    HEADER,
    LOCAL_DISK,
    NOF,
    SLICE,
    Snapshot,
    StaleView,
    TableConfig,
)
from kvcm.index.directory import Directory
from kvcm.index.table import IndexTable
from kvcm.instances import IndexInstance

LAYOUT = IndexLayout("pool", "model", "rev", 2, 2)
ID = LAYOUT.layout_id
D = bytes(32)
A = IndexInstance("a", "1", 63, ("a0", "a1"))
B = IndexInstance("b", "1", 0, ("b0", "b1"))
DIR = Directory("m", "d", (A, B), frozenset({"external"}))
TARGETS = [("a", "1"), ("b", "1")]


def table(capacity=256):
    return IndexTable(LAYOUT, DIR, TableConfig(capacity, 100, 10, shards=1), lambda: 10)


def put(t, key, rank, snapshot):
    ticket = t.touch_unknown(ID, key, rank, t.view_id)
    assert t.apply_slice_snapshot(ID, key, rank, ticket, snapshot)
    return ticket


def read(t, key=D, now=10):
    return t.query(ID, [key], TARGETS, now)["candidates"][0]["ranges"][0]


def test_layout_and_keys():
    assert HEADER.size == 24 and SLICE.size == 40
    # Explicit legacy settings preserve both the old keys and the layout fingerprint.
    legacy = replace(LAYOUT, with_pcp=True, hash_seed="0")
    assert (
        legacy.layout_id
        == "015e795eacab9f81547b264794ff6f5cd6a8725400d31d7e0db5e0244d9c0d79"
    )
    assert [d.hex() for d in legacy.hash_chain([1, 2, 3, 4, 5])] == [
        "c128b7907a1dcdcf1af44a0bf6a19917e5cdc31c640fd057aa2e1f1b3a8b3ac3",
        "10b452ce5db94eaaff2f0ac96274038b7510abec2d0af1a4fab7cccc2ac5a9b8",
    ]
    digest = b"\xab" * 32
    key = (
        "model@dcp:0@head_or_tp_rank:1@pp_rank:0@group:0"
        "@cache_role:kv@cache_family:default@" + digest.hex()
    )
    assert LAYOUT.physical_key(digest, 1) == key
    assert LAYOUT.parse_object_key(key) == (digest, 1)
    old_key = key.replace("@dcp:", "@pcp:0@dcp:")
    assert legacy.physical_key(digest, 1) == old_key
    assert legacy.parse_object_key(old_key) == (digest, 1)
    with pytest.raises(ValueError):
        legacy.parse_object_key(key)
    assert (
        len(
            {
                ID,
                replace(LAYOUT, with_pcp=True).layout_id,
                replace(LAYOUT, hash_seed="0").layout_id,
                replace(LAYOUT, revision="other").layout_id,
                replace(LAYOUT, put_step=2).layout_id,
            }
        )
        == 5
    )
    for invalid in (
        key[:-1],
        key + " ",
        old_key,
        key.replace("ab", "AB"),
        key.replace("rank:1", "rank:01"),
        key.replace("rank:1", "rank:2"),
        key.replace("model", "other"),
        key.replace("group:0", "group:1"),
    ):
        with pytest.raises(ValueError):
            LAYOUT.parse_object_key(invalid)
    with pytest.raises(ValueError):
        replace(LAYOUT, put_step=3)


def test_vllm_030_seed(monkeypatch):
    # The engine's seed is a layout property, independent of the index process.
    monkeypatch.setenv("PYTHONHASHSEED", "123")
    layout = replace(LAYOUT, block_size=128)
    assert layout.hash_seed == "vllm-none-hash"
    assert [d.hex() for d in layout.hash_chain(list(range(256)))] == [
        "dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02",
        "6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770",
    ]
    assert replace(layout, hash_seed="123").hash_chain(
        list(range(128))
    ) != layout.hash_chain(list(range(128)))


@pytest.mark.parametrize("seed", [0, True, None, "", " 0", "0 "])
def test_reject_invalid_seed(seed):
    with pytest.raises(ValueError, match="hash_seed"):
        replace(LAYOUT, hash_seed=seed)


@pytest.mark.parametrize("bad", [True, False, -1, 1.0, "1", None, 2**31])
def test_validate_untrusted_tail(bad):
    with pytest.raises(ValueError, match="invalid token_ids"):
        LAYOUT.hash_chain([0, 1, bad])


def test_directory_and_layout_isolation():
    for instance in (
        replace(B, slot=A.slot),
        replace(B, endpoints=A.endpoints),
        replace(B, instance_id="a"),
        replace(B, endpoints=("external", "b")),
    ):
        with pytest.raises(ValueError):
            replace(DIR, instances=(A, instance))
    with pytest.raises(ValueError):
        table().query("other", [D], TARGETS)
    with pytest.raises(ValueError):
        table().touch_unknown(ID, D, -1, 1)
    with pytest.raises(ValueError):
        table().query(ID, [bytes(8)], TARGETS)
    t = table()
    put(t, D, 0, Snapshot(10, ("a1",)))
    assert read(t)["remote"] == "0x1"  # same machine, wrong segment
    row = t.query(ID, [D], [("a", "0")])["candidates"][0]
    assert (
        row["status"] == "generation_mismatch" and row["ranges"][0]["unknown"] == "0x3"
    )


def test_transitions_and_ttl():
    t = table()
    for r in range(2):
        put(t, D, r, Snapshot(10, (f"a{r}", f"b{r}"), DISK))
    pending = t.touch_unknown(ID, D, 0, 1)
    assert t.query(ID, [D], TARGETS, 109)["pool_prefix_tokens"] == 2
    assert read(t, now=110)["unknown"] == "0x3"
    assert t.invalidate_slice(ID, D, 0, 1, 63)
    assert not t.apply_slice_snapshot(ID, D, 0, pending, Snapshot(10, ("a0",)))
    a, b = t.query(ID, [D], TARGETS)["candidates"]
    assert a["ranges"][0]["unknown"] == "0x1" and b["local_prefix_tokens"] == 2
    t.invalidate_slice(ID, D, 0, 1, 0)
    assert t.query(ID, [D], TARGETS)["pool_prefix_tokens"] == 0
    assert read(t)["disk"] == "0x3"
    t.invalidate_slice(ID, D, 0, 1)
    assert read(t)["disk"] == "0x2"
    put(t, D, 0, Snapshot(10, error="OBJECT_NOT_FOUND"))
    assert read(t, now=19)["missing"] == "0x1"
    assert read(t, now=20)["unknown"] == "0x1"
    t.touch_unknown(ID, D, 0, 1, stored=True)
    assert read(t)["missing"] == "0x0"
    for snap in [
        Snapshot(10, ("unknown",)),
        Snapshot(10, ("external", "broken")),
        Snapshot(10),
        Snapshot(10, error="REPLICA_IS_NOT_READY"),
        Snapshot(10, error="timeout"),
    ]:
        put(t, D, 0, snap)
        assert read(t)["unknown"] == "0x1"


@pytest.mark.parametrize(
    "order", list(permutations(("stored", "evict", "switch", "reply")))
)
def test_late_cas(order):
    t = table()
    ticket = t.touch_unknown(ID, D, 0, 1)
    for i, op in enumerate(order):
        if op == "stored":
            t.touch_unknown(ID, D, 0, t.view_id, stored=True)
        elif op == "evict":
            assert t.evict(0, 1) == 1
            t.touch_unknown(ID, D, 0, t.view_id)
        elif op == "switch":
            t.switch_view(ID, 2, replace(DIR, directory_epoch="d2"))
            t.touch_unknown(ID, D, 0, 2)
            with pytest.raises(StaleView):
                t.touch_unknown(ID, D, 0, 1)
        else:
            assert t.apply_slice_snapshot(ID, D, 0, ticket, Snapshot(10, ("a0",))) == (
                i == 0
            )
            assert not t.apply_slice_snapshot(ID, D, 0, ticket, Snapshot(10, ("a0",)))
    assert read(t)["unknown"] == "0x3"


def test_clock_and_concurrent_cas():
    t = table(capacity=3)
    one, two = bytes([1]) * 32, bytes([2]) * 32
    for key in (D, one):
        put(t, key, 0, Snapshot(10, ("external",)))
    t.touch_unknown(ID, two, 0, 1)
    assert t.evict(0, 3) == 1  # unknown ahead of cold live keys
    assert read(t)["remote"] == "0x1"
    assert t.evict(0, 2) == 1
    assert read(t)["remote"] == "0x1"
    assert read(t, one)["remote"] == "0x0"
    ticket = t.touch_unknown(ID, D, 0, 1)
    with ThreadPoolExecutor(8) as workers:
        wins = list(
            workers.map(
                lambda _: t.apply_slice_snapshot(
                    ID, D, 0, ticket, Snapshot(10, ("a0",))
                ),
                range(32),
            )
        )
    assert sum(wins) == 1


@pytest.mark.parametrize("full", [True, False])
def test_query_rechecks_expiry_and_retired_view(full):
    t = table()
    put(t, D, 0, Snapshot(10, ("a0",)))
    put(t, D, 1, Snapshot(10, ("a1",)))
    t.clock = lambda: 110
    with pytest.raises(StaleView):
        t.query(ID, [D], TARGETS, 109, include_ranges=full)
    t.clock = lambda: 10

    class SwitchingChain(list):
        def __iter__(self):
            yield D
            t.switch_view(ID, 2, DIR)
            assert t.stats()["retired_shards"] == 1
            t.reclaim(1)
            assert t.stats()["retired_shards"] == 0
            yield D

    with pytest.raises(StaleView):
        t.query(ID, SwitchingChain(), TARGETS, include_ranges=full)
    assert read(t)["unknown"] == "0x3"


def test_deadline_after_pool_gap_matters_only_for_requested_ranges():
    t = table()
    seq = LAYOUT.hash_chain(list(range(6)))
    for r in range(2):
        put(t, seq[0], r, Snapshot(10, (f"a{r}",)))
        put(t, seq[2], r, Snapshot(10, error="OBJECT_NOT_FOUND"))
    t.clock = lambda: 20  # short negative TTL expires while scanning the tail
    with pytest.raises(StaleView):
        t.query(ID, seq, TARGETS, 19)
    short = t.query(ID, seq, TARGETS, 19, include_ranges=False)
    assert short["pool_prefix_tokens"] == 2
    assert short == lengths_only(t.query(ID, seq, TARGETS, 20))


def test_partial_miss_blocks_fill_but_not_pool():
    t = table()
    for r in range(2):
        put(t, D, r, Snapshot(10, (f"a{r}", f"b{r}")))
    t.invalidate_slice(ID, D, 1, 1, A.slot)
    result = t.query(ID, [D], TARGETS)
    assert result["pool_prefix_tokens"] == 2
    assert result["candidates"][0]["fillable_prefix_tokens"] == 0
    assert result["candidates"][1]["fillable_prefix_tokens"] == 2
    assert result["candidates"][0]["ranges"][0]["unknown"] == "0x2"


def lengths_only(result):
    return {**result, "candidates": [{**c, "ranges": []} for c in result["candidates"]]}


def test_long_shared_branches_and_middle_hole():
    t = table(1024)
    tokens = list(range(1024))
    parent = hashlib.sha256(pickle.dumps("vllm-none-hash", protocol=5)).digest()
    reference = []
    for i in range(0, len(tokens), 2):
        parent = hashlib.sha256(
            pickle.dumps((parent, tuple(tokens[i : i + 2]), None), protocol=5)
        ).digest()
        reference.append(parent)
    assert LAYOUT.hash_chain(tokens) == reference
    fork = LAYOUT.hash_chain(tokens[:512] + [42, 43] + tokens[514:])
    assert fork[:256] == reference[:256] and fork[256] != reference[256]
    for key in reference + fork[259:]:
        for r in range(2):
            put(t, key, r, Snapshot(10, (f"a{r}",)))

    targets = [*reversed(TARGETS), ("stale", "2")]
    for seq, depth in ((reference, 512), (fork, 256), ([], 0)):
        full = t.query(ID, seq, targets)
        assert full == t.query(ID, seq, targets, include_ranges=True)
        assert full["pool_prefix_tokens"] == depth * 2
        b, a, stale = full["candidates"]
        assert a["local_prefix_tokens"] == b["fillable_prefix_tokens"] == depth * 2
        assert stale["status"] == "generation_mismatch"
        assert stale["local_prefix_tokens"] == stale["fillable_prefix_tokens"] == 0
        if seq == fork:
            assert [
                (x["start"], x["end"], x["unknown"], x["remote"]) for x in b["ranges"]
            ] == [
                (0, 256, "0x0", "0x3"),
                (256, 259, "0x3", "0x0"),
                (259, 512, "0x0", "0x3"),
            ]
        it = iter(seq)
        assert t.query(ID, it, targets, include_ranges=False) == lengths_only(full)
        assert list(it) == seq[depth + 1 :]


def test_lengths_continue_pool_after_all_candidates_exit():
    t = table()
    seq = LAYOUT.hash_chain(list(range(10)))
    for j, key in enumerate(seq):
        for r in range(2):
            put(t, key, r, Snapshot(10, ("external",)))
        if j == 0:
            for inst in (A, B):
                assert t.invalidate_slice(ID, key, 1, t.view_id, inst.slot)
    result = t.query(ID, seq, TARGETS, include_ranges=False)
    assert result["pool_prefix_tokens"] == 10
    assert all(c["fillable_prefix_tokens"] == 0 for c in result["candidates"])
    assert result == lengths_only(t.query(ID, seq, TARGETS))


def test_all_64_slots_exit_at_different_depths():
    members = tuple(
        IndexInstance(str(i), "1", i, (f"{i}:0", f"{i}:1")) for i in range(64)
    )
    t = IndexTable(
        LAYOUT, Directory("m", "d", members), TableConfig(128, 100, 10, 1), lambda: 10
    )
    seq = LAYOUT.hash_chain(list(range(128)))
    for j, key in enumerate(seq):
        for r in range(2):
            endpoints = tuple(m.endpoints[r] for m in members[j:])
            put(t, key, r, Snapshot(10, endpoints))
        if j:
            assert t.invalidate_slice(ID, key, 1, 1, j - 1)
    targets = [(m.instance_id, "1") for m in reversed(members)]
    result = t.query(ID, seq, targets)
    assert lengths_only(result) == t.query(ID, seq, targets, include_ranges=False)
    for i, candidate in enumerate(result["candidates"]):
        assert (
            candidate["local_prefix_tokens"]
            == candidate["fillable_prefix_tokens"]
            == (64 - i) * 2
        )
        if i:
            assert candidate["ranges"][1]["remote"] == "0x1"
            assert candidate["ranges"][1]["unknown"] == "0x2"


def test_random_against_sets():
    rng = random.Random(823)
    for _ in range(100):
        t = table()
        seq = [rng.randbytes(32) for _ in range(10)]
        facts = []
        for key in seq:
            block = []
            for r in range(2):
                owners = {o for o in ("a", "b", "external") if rng.getrandbits(1)}
                media = rng.randrange(8)
                unknown = rng.randrange(12) == 0
                block.append((owners, media, unknown))
                if not unknown:
                    eps = tuple(o if o == "external" else f"{o}{r}" for o in owners)
                    put(
                        t,
                        key,
                        r,
                        Snapshot(
                            10,
                            eps,
                            media,
                            None if owners or media else "OBJECT_NOT_FOUND",
                        ),
                    )
            facts.append(block)
        actual = t.query(ID, seq, TARGETS)
        assert lengths_only(actual) == t.query(ID, seq, TARGETS, include_ranges=False)
        for (name, _), result in zip(TARGETS, actual["candidates"]):
            pool = local = fill = 0
            expanded: list[dict] = []
            for run in result["ranges"]:
                assert run["start"] == len(expanded)
                expanded.extend([run] * (run["end"] - run["start"]))
            assert len(expanded) == len(seq)
            for j, block in enumerate(facts):
                if pool == j * 2 and all(o and not u for o, _, u in block):
                    pool += 2
                if local == j * 2 and all(name in o and not u for o, _, u in block):
                    local += 2
                if fill == j * 2 and all(o and not u for o, _, u in block):
                    fill += 2
                for r, (owners, media, unknown) in enumerate(block):
                    expected = set()
                    if unknown:
                        expected.add("unknown")
                    else:
                        if name not in owners:
                            expected.add(
                                "remote"
                                if owners
                                else "media_only"
                                if media
                                else "missing"
                            )
                        for flag, label in (
                            (DISK, "disk"),
                            (LOCAL_DISK, "local_disk"),
                            (NOF, "nof"),
                        ):
                            if media & flag:
                                expected.add(label)
                    assert {
                        k
                        for k, v in expanded[j].items()
                        if isinstance(v, str) and int(v, 16) & (1 << r)
                    } == expected
            assert actual["pool_prefix_tokens"] == pool
            assert result["local_prefix_tokens"] == local
            assert result["fillable_prefix_tokens"] == fill
