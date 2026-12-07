"""DeepInfer 的存储接口，只有 Python 骨架。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class MooncakePoolConfig:
    """单副本 DRAM 测试配置。

    segment_bytes 是存储进程挂到 Master 的 DRAM 容量，默认 1 GiB。
    worker 的 global_segment_size 另配，默认 0。
    metadata_server 用来找传输端点，不选择 TCP 或 RDMA。
    """

    master_address: str
    segment_bytes: int = 1024**3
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
    """block、SWA 各用一套 Mooncake Store；服务端口也须在部署时隔离。"""

    block: MooncakePoolConfig
    swa: MooncakePoolConfig

    def __post_init__(self) -> None:
        if self.block.master_address == self.swa.master_address:
            raise ValueError("block and SWA must use different master addresses")


class StorageBackend(ABC):
    """不透明对象接口；key 由引擎生成，buffer 为连续的 host bytes。

    实现必须在调用返回（含抛错）前停止访问调用方 buffer；若 native I/O
    超时后仍在途，须先 drain 或隔离到实现自己持有的 buffer。
    """

    @abstractmethod
    def put(self, key: str, source: memoryview) -> None:
        """发布一个完整对象；写失败抛异常。"""
        raise NotImplementedError

    @abstractmethod
    def get_into(self, key: str, target: memoryview) -> bool:
        """仅完整写入为 True，明确 miss 为 False，其余抛错。非 True 不可消费。"""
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
