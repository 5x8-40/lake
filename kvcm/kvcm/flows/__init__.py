"""编排层：复合流程 = 原子操作的编排。

本层代码只调原子操作层接口；后端 key、段、租约、client 身份、rank 等
概念不允许出现在本层。
"""

from kvcm.flows.demote import DemoteError, DemoteFlow, DemoteResult
from kvcm.flows.drain import DrainError, DrainFlow, DrainMode, DrainResult
from kvcm.flows.move import MoveError, MoveFlow, MoveResult
from kvcm.flows.prefetch import PrefetchError, PrefetchFlow
from kvcm.flows.promote import PromoteError, PromoteFlow, PromoteResult
from kvcm.flows.release import (
    ReleaseError,
    ReleaseFlow,
    ReleaseLevel,
    ReleaseResult,
)
from kvcm.flows.session_end import (
    SessionEndError,
    SessionEndFlow,
    SessionEndResult,
)

__all__ = [
    "DemoteError",
    "DemoteFlow",
    "DemoteResult",
    "DrainError",
    "DrainFlow",
    "DrainMode",
    "DrainResult",
    "MoveError",
    "MoveFlow",
    "MoveResult",
    "PrefetchError",
    "PrefetchFlow",
    "PromoteError",
    "PromoteFlow",
    "PromoteResult",
    "ReleaseError",
    "ReleaseFlow",
    "ReleaseLevel",
    "ReleaseResult",
    "SessionEndError",
    "SessionEndFlow",
    "SessionEndResult",
]
