# DeepInfer-turbo Dual-Pool Mooncake L2 KVCM Adapter (Phase 1: `role=N`)

Clean-room Apache 2.0 drop-in adapter bringing dual-pool (`block` + `swa` tenants)
Mooncake L2 KV cache pooling to `DeepInfer-turbo` (8× Ascend950DT, HCE 3.0
`aarch64`, CANN 9.3.0, Python 3.12) for colocated `role=N` deployments (e.g.
DP8×CP1 cross-rank L1+L2 prefix sharing).

## Directory Layout

```text
adapters/deepinfer_turbo/
├── overlay/
│   └── deepinfer_turbo/kv_cache/
│       ├── transfer/backends/
│       │   ├── __init__.py
│       │   └── mooncake_dual_pool.py   # DualPoolMooncakeBackend + MooncakePoolClient
│       ├── worker_agent.py             # WorkerKVAgent + 2 MiB HostStagingPool + CP>1 Gloo
│       └── l2_cascade.py               # L2CascadeHook + _InflightStoreTracker
├── scripts/
│   ├── start_dual_mooncake_masters.sh  # Isolated block (:50151) + swa (:50251) launcher
│   ├── stop_dual_mooncake_masters.sh   # Clean shutdown (segment holders -> masters)
│   ├── store_segment_holder.py         # Pure DRAM segment holder process
│   └── apply_to_deepinfer_turbo.py     # Idempotent non-git --check / --apply / --revert installer
├── patches/
│   ├── 0001-serve-role-n-kv-pool.patch      # Unlock role=N + MooncakeStoreConnector in serve.py
│   ├── 0002-env-check-mooncake-store.patch  # Verify mooncake.store when cfg.kv_pool is enabled
│   ├── 0003-zero-copy-l2-cascade.patch      # Hook L2CascadeHook into ZeroCopyController
│   └── 0004-engine-core-l2-hook.patch       # Attach L2CascadeHook in EngineCore._build_prefix_cache
└── tests/                              # Pure-CPU pytest suite (pytest -m cpu)
```

## Installing Mooncake on Ascend CANN 9.3.0 + HCE 3.0 (`aarch64` / Python 3.12)

> **Important**: **DO NOT** run `pip install mooncake-transfer-engine` — the default
> package is compiled with CUDA (`-DUSE_CUDA=ON`) and dynamically links `libcuda.so.1`,
> which fails to import on Ascend containers.
>
> **Container probe confirmation (`deepinfer-turbo:v5`)**: CANN 9.3.0 in
> `deepinfer-turbo:v5` on HCE 3.0 (`glibc 2.38`) ships `libascendcl.so`,
> `libcann_hixl.so`, `libllm_datadist.so`, and `libmetadef.so`, confirming full
> eligibility for the primary `mooncake-transfer-engine-npu==0.3.14.post1`
> (`manylinux_2_35_aarch64`) wheel. Note that minimal HCE 3.0 images may need
> `libibverbs` and `libnl3` RPMs installed, and standalone Mooncake smoke tests
> outside `MooncakePoolClient` (which handles lazy OpenSSL 3 preload) can set
> `LD_PRELOAD=/usr/lib64/libcrypto.so.3:/usr/lib64/libssl.so.3`.

Check whether `libllm_datadist.so` is present in CANN 9.3.0 first:

```bash
find -L /usr/local/Ascend/cann-9.3.0 -maxdepth 4 \
  \( -name "libascendcl*.so*" -o -name "libllm_datadist*.so*" -o -name "libcann_hixl*.so*" \) \
  2>/dev/null | sort
```

Pick one prebuilt `cp312` `aarch64` wheel (HCE 3.0 provides `glibc 2.38`, satisfying
both `manylinux_2_35` and `manylinux_2_28`; both wheels bundle `mooncake.engine`,
`mooncake.store`, and `mooncake_master`):

1. **Primary (Ascend NPU build — `ascend` + `tcp`)**, when `libllm_datadist.so` is present:

```bash
source /usr/local/Ascend/cann-9.3.0/set_env.sh
source /opt/recipe-venv/bin/activate
mkdir -p /opt/pkg-cache/mooncake
pip download -d /opt/pkg-cache/mooncake "mooncake-transfer-engine-npu==0.3.14.post1"
pip install --no-index --find-links=/opt/pkg-cache/mooncake \
  "mooncake-transfer-engine-npu==0.3.14.post1"
```

2. **Zero-CANN fallback (`tcp` + Host Staging)**, when `libllm_datadist.so` is absent
   or when running the Phase 1 TCP baseline:

```bash
source /opt/recipe-venv/bin/activate
mkdir -p /opt/pkg-cache/mooncake
pip download -d /opt/pkg-cache/mooncake "mooncake-transfer-engine-non-cuda==0.3.14"
pip install --no-index --find-links=/opt/pkg-cache/mooncake \
  "mooncake-transfer-engine-non-cuda==0.3.14"
```

> In proxy-restricted environments with TLS-MITM, configure proxy variables and CA /
> `--trusted-host` flags in your shell per `/opt/DeepInfer-turbo/docs/ops/cann-9.3.0-install-20261201.md`
> (or fetch wheel URLs via `/opt/DeepInfer-turbo/scripts/lib/fetch.sh`). Never commit
> proxy credentials or internal IPs into scripts or configs.

## Deploying the Overlay

```bash
# Dry-run check
python3 adapters/deepinfer_turbo/scripts/apply_to_deepinfer_turbo.py \
  --target /opt/DeepInfer-turbo --check

# Idempotent apply (backs up any overwritten file)
python3 adapters/deepinfer_turbo/scripts/apply_to_deepinfer_turbo.py \
  --target /opt/DeepInfer-turbo --apply

# Full revert
python3 adapters/deepinfer_turbo/scripts/apply_to_deepinfer_turbo.py \
  --target /opt/DeepInfer-turbo --revert
```

## Launching Dual Mooncake Masters (`small_16g` Defaults)

```bash
# Dry-run validation
bash adapters/deepinfer_turbo/scripts/start_dual_mooncake_masters.sh --dry-run

# Start block (16 GiB DRAM, :50151 / metrics :9103) + swa (2 GiB DRAM, :50251 / metrics :9203)
HOST_IP=<HOST_IP> MOONCAKE_PROTOCOL=tcp \
  bash adapters/deepinfer_turbo/scripts/start_dual_mooncake_masters.sh

# Stop cleanly
bash adapters/deepinfer_turbo/scripts/stop_dual_mooncake_masters.sh
```

## Running Pure-CPU Unit Tests

```bash
pytest -c adapters/deepinfer_turbo/pytest.ini adapters/deepinfer_turbo/tests -m cpu -v
```
