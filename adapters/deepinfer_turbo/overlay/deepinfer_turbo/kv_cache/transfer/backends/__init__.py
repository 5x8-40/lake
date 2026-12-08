# SPDX-License-Identifier: Apache-2.0
"""Mooncake transfer backend adapters for DeepInfer-turbo L2 KV pooling."""

from __future__ import annotations

from .mooncake_dual_pool import (
    ALLOWED_PROTOCOLS,
    DEFAULT_BLOCK_MASTER,
    DEFAULT_KV_POOL_TTL_S,
    DEFAULT_METADATA_SERVER,
    DEFAULT_PROTOCOL,
    DEFAULT_SWA_MASTER,
    KV_POOL_TENANTS,
    SMALL_16G_PRESET,
    WORKER_GLOBAL_SEGMENT_SIZE,
    DualPoolConfig,
    DualPoolMooncakeBackend,
    MooncakeErrorCode,
    MooncakePoolClient,
    MooncakeTenantConfig,
    ensure_npu_acl_context,
    is_swa_key,
    load_ascend_local_comm_res,
    preload_openssl_globally,
)

__all__ = [
    "ALLOWED_PROTOCOLS",
    "DEFAULT_BLOCK_MASTER",
    "DEFAULT_KV_POOL_TTL_S",
    "DEFAULT_METADATA_SERVER",
    "DEFAULT_PROTOCOL",
    "DEFAULT_SWA_MASTER",
    "KV_POOL_TENANTS",
    "SMALL_16G_PRESET",
    "WORKER_GLOBAL_SEGMENT_SIZE",
    "DualPoolConfig",
    "DualPoolMooncakeBackend",
    "MooncakeErrorCode",
    "MooncakePoolClient",
    "MooncakeTenantConfig",
    "ensure_npu_acl_context",
    "is_swa_key",
    "load_ascend_local_comm_res",
    "preload_openssl_globally",
]
