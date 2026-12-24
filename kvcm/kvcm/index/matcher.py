"""Single pass over a request. Input bits are slots; output bits are slices."""

from collections.abc import Iterable, Sequence
from typing import Any

from .config import DISK, HEADER, LOCAL_DISK, NOF, SLICE, Dram
from .directory import Directory


def _record_exits(exited: int, lengths: dict[int, int], tokens: int) -> None:
    # Each slot exits a given prefix cursor at most once in the whole scan.
    while exited:
        bit = exited & -exited
        lengths[bit] = tokens
        exited ^= bit


def match(
    rows: Iterable[bytes | None],
    directory: Directory,
    candidates: Sequence[tuple[str, str]],
    slices: int,
    block_size: int,
    now_ms: int,
    *,
    include_ranges: bool = True,
) -> tuple[dict[str, Any], int | None]:
    all_slices = (1 << slices) - 1
    slots: list[int] = []
    targets = 0
    results: list[dict[str, Any]] = []
    for name, generation in candidates:
        inst = directory.by_id.get(name)
        slot = 1 << inst.slot if inst and inst.generation == generation else 0
        slots.append(slot)
        targets |= slot
        results.append(
            {
                "instance_id": name,
                "generation": generation,
                "status": "ok" if slot else "generation_mismatch",
                "local_prefix_tokens": 0,
                "fillable_prefix_tokens": 0,
                "ranges": [],
            }
        )

    active_local = active_fillable = targets
    local_lengths = {0: 0}  # slot mask 0 denotes a generation mismatch
    fillable_lengths = {0: 0}
    previous: list[tuple[int, ...] | None] = (
        [None] * len(slots) if include_ranges else []
    )
    # Transpose only the exceptions to "known and absent" for range output.
    # Index by bit_length: 1..64 are real slots, 0 is always unknown.
    local = [0] * 65 if include_ranges else []
    uncertain = [all_slices] + [0] * 64 if include_ranges else []
    pool = 0
    deadline = None
    previous_missing = False
    for j, row in enumerate(rows):
        # Adjacent missing rows have identical masks, even for stale candidates.
        if row is None and previous_missing:
            for result in results:
                result["ranges"][-1]["end"] = j + 1
            continue
        previous_missing = row is None
        local_mask, fillable_mask = active_local, active_fillable
        available = unavailable = disk = local_disk = nof = 0
        if row is not None:
            for r in range(slices):
                known, present, _, expiry, dram, media = SLICE.unpack_from(
                    row, HEADER.size + r * SLICE.size
                )
                if expiry <= now_ms:
                    continue
                if deadline is None or expiry < deadline:
                    deadline = expiry
                bit = 1 << r
                if dram == Dram.PRESENT:
                    available |= bit
                    local_mask &= present
                    fillable_mask &= known
                if not include_ranges:
                    continue
                if dram == Dram.ABSENT:
                    unavailable |= bit
                if media:
                    if media & DISK:
                        disk |= bit
                    if media & LOCAL_DISK:
                        local_disk |= bit
                    if media & NOF:
                        nof |= bit
                holders = targets & present
                while holders:
                    pos = holders.bit_length()
                    local[pos] |= bit
                    holders ^= 1 << (pos - 1)
                unverified = targets & ~known
                while unverified:
                    pos = unverified.bit_length()
                    uncertain[pos] |= bit
                    unverified ^= 1 << (pos - 1)

        start = j * block_size
        if pool == start and available == all_slices:
            if local_mask != active_local:
                _record_exits(active_local ^ local_mask, local_lengths, start)
                active_local = local_mask
            if fillable_mask != active_fillable:
                _record_exits(active_fillable ^ fillable_mask, fillable_lengths, start)
                active_fillable = fillable_mask
            pool += block_size
        elif not include_ranges:
            # All remaining candidates end at the same depth as the pool.
            break
        if not include_ranges:
            continue

        unresolved = all_slices ^ (available | unavailable)
        other = disk | local_disk | nof
        # These three masks describe the pool, independent of the candidate.
        disk_hex, local_disk_hex, nof_hex = hex(disk), hex(local_disk), hex(nof)
        for i, slot in enumerate(slots):
            pos = slot.bit_length()
            unknown = unresolved | uncertain[pos]
            remote = available & ~(local[pos] | unknown)
            no_dram = unavailable & ~unknown
            missing = no_dram & ~other
            media_only = no_dram & other
            masks = (remote, unknown, missing, media_only, disk, local_disk, nof)
            ranges = results[i]["ranges"]
            if previous[i] == masks:
                ranges[-1]["end"] = j + 1
            else:
                previous[i] = masks
                ranges.append(
                    {
                        "start": j,
                        "end": j + 1,
                        "remote": hex(remote),
                        "unknown": hex(unknown) if unknown else "0x0",
                        "missing": hex(missing) if missing else "0x0",
                        "media_only": hex(media_only) if media_only else "0x0",
                        "disk": disk_hex,
                        "local_disk": local_disk_hex,
                        "nof": nof_hex,
                    }
                )
        if row is not None:
            for slot in slots:
                if slot:
                    local[slot.bit_length()] = uncertain[slot.bit_length()] = 0

    for slot, result in zip(slots, results):
        result["local_prefix_tokens"] = local_lengths.get(slot, pool)
        result["fillable_prefix_tokens"] = fillable_lengths.get(slot, pool)
    return {
        "master_epoch": directory.master_epoch,
        "directory_epoch": directory.directory_epoch,
        "block_size": block_size,
        "slice_count": slices,
        "pool_prefix_tokens": pool,
        "candidates": results,
    }, deadline
