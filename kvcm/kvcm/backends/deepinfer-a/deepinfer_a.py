"""deepinfer-A 的独立存储接口；不加载运行时或 native 绑定。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class MooncakePoolConfig:
    """单个 DRAM 池的部署配置；segment_bytes 为每个挂载 client 的字节数。"""

    master_address: str
    segment_bytes: int
    metadata_server: str = "P2PHANDSHAKE"

    def __post_init__(self) -> None:
        for field in ("master_address", "metadata_server"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"{field} must be a non-empty, trimmed string")
        if (
            isinstance(self.segment_bytes, bool)
            or not isinstance(self.segment_bytes, int)
            or self.segment_bytes <= 0
        ):
            raise ValueError("segment_bytes must be a positive integer")


@dataclass(frozen=True)
class DeepInferConfig:
    """block 和 SWA 各使用一套 Mooncake Store。"""

    block: MooncakePoolConfig
    swa: MooncakePoolConfig

    def __post_init__(self) -> None:
        if self.block.master_address == self.swa.master_address:
            raise ValueError("block and SWA must use different master addresses")


class StorageBackend(ABC):
    """不透明对象接口，buffer 为连续的 host bytes，调用完成前不得复用。"""

    @abstractmethod
    def put(self, key: str, source: memoryview) -> None:
        """发布一个完整对象；写失败抛异常。"""
        raise NotImplementedError

    @abstractmethod
    def get_into(self, key: str, target: memoryview) -> bool:
        """完整填入可写 target 才为 True；明确未命中为 False，其余失败抛异常。"""
        raise NotImplementedError

    @abstractmethod
    def exists(self, key: str) -> bool:
        """检查瞬时存在性；查询失败抛异常，不保证后续读取成功。"""
        raise NotImplementedError


class MooncakeDramStore(StorageBackend):
    """单池占位实现，不建立连接，不返回假 miss。"""

    def __init__(self, config: MooncakePoolConfig) -> None:
        self.config = config

    def put(self, key: str, source: memoryview) -> None:
        raise NotImplementedError("Mooncake DRAM put is not connected")

    def get_into(self, key: str, target: memoryview) -> bool:
        raise NotImplementedError("Mooncake DRAM get_into is not connected")

    def exists(self, key: str) -> bool:
        raise NotImplementedError("Mooncake DRAM exists is not connected")
