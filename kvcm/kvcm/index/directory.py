"""Immutable, externally versioned deployment directory."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from kvcm.instances import IndexInstance


@dataclass(frozen=True, slots=True)
class Directory:
    master_epoch: str
    directory_epoch: str
    instances: tuple[IndexInstance, ...]
    external: frozenset[str] = frozenset()
    reverse: Mapping[str, tuple[int, int]] = field(init=False)
    by_id: Mapping[str, IndexInstance] = field(init=False)
    mask: int = field(init=False)

    def __post_init__(self) -> None:
        if not self.instances or isinstance(self.external, str):
            raise ValueError("invalid directory")
        object.__setattr__(self, "instances", tuple(self.instances))
        object.__setattr__(self, "external", frozenset(self.external))
        for text in (self.master_epoch, self.directory_epoch, *self.external):
            if not isinstance(text, str) or not text or text != text.strip():
                raise ValueError("empty epoch or endpoint")
        mask = 0
        by_id: dict[str, IndexInstance] = {}
        reverse: dict[str, tuple[int, int]] = {}
        for instance in self.instances:
            bit = 1 << instance.slot
            if mask & bit or instance.instance_id in by_id:
                raise ValueError("duplicate slot or instance")
            mask |= bit
            by_id[instance.instance_id] = instance
            for rank, endpoint in enumerate(instance.endpoints):
                if endpoint in reverse or endpoint in self.external:
                    raise ValueError("ambiguous endpoint")
                reverse[endpoint] = (instance.slot, rank)
        object.__setattr__(self, "mask", mask)
        object.__setattr__(self, "by_id", MappingProxyType(by_id))
        object.__setattr__(self, "reverse", MappingProxyType(reverse))

    def positions(self, endpoints: tuple[str, ...], rank: int) -> int | None:
        """A registered off-target segment can supply the slice but isn't local."""
        present = 0
        for ep in endpoints:
            if ep in self.external:
                continue
            owner = self.reverse.get(ep)
            if owner is None:
                return None
            slot, target_rank = owner
            if rank == target_rank:
                present |= 1 << slot
        return present
