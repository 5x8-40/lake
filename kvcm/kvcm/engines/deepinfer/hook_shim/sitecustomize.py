"""Python 启动期自动激活 DeepInfer 零侵入双池 Mooncake 钩子。

用法（无需改动 DeepInfer 源码，自动覆盖主进程及所有 spawn/fork worker）：
    PYTHONPATH=/path/to/lake/kvcm/kvcm/engines/deepinfer/hook_shim:$PYTHONPATH \
    KVSTORE_DUAL_POOL=1 \
    python3 serve.py ...
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if os.environ.get("KVSTORE_DUAL_POOL") == "1":
    _kvcm_root = str(Path(__file__).resolve().parents[4])
    if _kvcm_root not in sys.path:
        sys.path.insert(0, _kvcm_root)
    try:
        from kvcm.engines.deepinfer.serve_dual_pool_hook import install_dual_pool_hook

        install_dual_pool_hook()
    except Exception as _exc:
        print(
            f"[deepinfer-dual-pool sitecustomize] failed to install hook: {_exc}",
            file=sys.stderr,
            flush=True,
        )
