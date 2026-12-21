"""Single pass over a request. Input bits are slots; output bits are slices."""

from collections.abc import Iterable, Sequence
from typing import Any

from .config import DISK, HEADER, LOCAL_DISK, NOF, SLICE, Dram
from .directory import Directory


def match(
    rows: Iterable[bytes | None],
    directory: Directory,
    candidates: Sequence[tuple[str, str]],
    slices: int,
    block_size: int,
    now_ms: int,
) -> tuple[dict[str, Any], int | None]:
    all_slices = (1 << slices) - 1
    slots = []
    results: list[dict[str, Any]] = []
    for name, generation in candidates:
        inst = directory.by_id.get(name)
        slot = 1 << inst.slot if inst and inst.generation == generation else 0
        slots.append(slot)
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

    previous: list[tuple[int, ...] | None] = [None] * len(slots)
    pool = 0
    deadline = None
    for j, row in enumerate(rows):
        local = [0] * len(slots)
        absent = [0] * len(slots)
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
                elif dram == Dram.ABSENT:
                    unavailable |= bit
                if media & DISK:
                    disk |= bit
                if media & LOCAL_DISK:
                    local_disk |= bit
                if media & NOF:
                    nof |= bit
                for i, slot in enumerate(slots):
                    if present & slot:
                        local[i] |= bit
                    elif known & slot:
                        absent[i] |= bit

        start = j * block_size
        if pool == start and available == all_slices:
            pool += block_size
        other = disk | local_disk | nof
        for i, result in enumerate(results):
            remote = absent[i] & available
            no_dram = absent[i] & unavailable
            unknown = all_slices ^ (local[i] | remote | no_dram)
            if result["local_prefix_tokens"] == start and local[i] == all_slices:
                result["local_prefix_tokens"] += block_size
            if (
                result["fillable_prefix_tokens"] == start
                and local[i] | remote == all_slices
            ):
                result["fillable_prefix_tokens"] += block_size
            missing = no_dram & ~other
            media_only = no_dram & other
            masks = (remote, unknown, missing, media_only, disk, local_disk, nof)
            ranges = result["ranges"]
            if previous[i] == masks:
                ranges[-1]["end"] = j + 1
            else:
                previous[i] = masks
                ranges.append(
                    {
                        "start": j,
                        "end": j + 1,
                        "remote": hex(remote),
                        "unknown": hex(unknown),
                        "missing": hex(missing),
                        "media_only": hex(media_only),
                        "disk": hex(disk),
                        "local_disk": hex(local_disk),
                        "nof": hex(nof),
                    }
                )
    return {
        "master_epoch": directory.master_epoch,
        "directory_epoch": directory.directory_epoch,
        "block_size": block_size,
        "slice_count": slices,
        "pool_prefix_tokens": pool,
        "candidates": results,
    }, deadline
