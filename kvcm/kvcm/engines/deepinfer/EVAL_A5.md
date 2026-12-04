# DeepInfer 昇腾 A5 8 卡双池 Mooncake KV Cache 评估报告与冷启动手册

- **日期**：2026-12-04（UTC+8）
- **实测环境**：`hyperinstance-46jgn-kzgsg-002-00001`（8× Ascend 950DT / 单卡 96 GiB HBM，2.2 TiB Host RAM，IP `172.18.158.71`）
- **容器与代码基线**：
  - 容器：`deepinfer_kv`（`registry-cbu.huawei.com/a5/deepinfer:deepinfer_a5_v3`）
  - DeepInfer：`/home/ma-user/AscendCloud/DeepInfer`
  - 模型权重：`/data/models/DeepSeek-V4.1-Flash-1017`
  - KVCM 联调分支：`cursor/deepinfer-a5-bringup`，HEAD `be92663`（含 `9c4ec1b` 与 `be92663` 两项真机加固修复，全量 `kvcm` 单测 466 passed / 9 skipped，文档链接 0 broken）
- **关联文档**：[双池架构设计](./DESIGN.md)、[实施计划](./PLAN.md)、[双池部署脚本说明](./scripts/README.md)、[A5 源码编译手册](./deploy/a5-build/README.md)、[Phase 3 一键评估脚本](./scripts/eval_a5_phase3.sh)

---

## 1. 总结结论

| 验收维度 | 结果 | 关键证据 |
| --- | --- | --- |
| 8 卡 `serve.py` 零侵入双池拉起 | **通过** | 8 个 DP Worker（`18100`–`18107`）+ Router（`:8000`）全部 `[ExtKVStore] ready=True`，单卡权重常驻 48.44 GiB HBM |
| 双池路由与零回退（`be92663`） | **通过** | `put_batch unavailable count = 0`；Block Master（`:9103`）`put_start=0` / `batch_put_end_items=689`，SWA Master（`:9203`）`batch_put=0` / `key_count=16` |
| 长上下文跨卡精确召回 | **通过** | 4.5k / 10k / 16k 三档 × 3 轮 × 4 目标共 **36/36（100%）** 精确命中摘要与预算字段 |
| 双池驱逐完全隔离 | **通过** | 向 16 GiB Block 池写入 16.0 GiB（~2.0 GiB/s）触发 3 轮驱逐（驱逐 1,210 key / 2.11 GiB），SWA 池全程保持 `key_count=16`、`evictions=0` |
| 传输协议与容器 CANN 结论 | **已定位** | CANN 9.1.0 下 `--protocol ascend`（HIXL/UB）4 阶段冒烟与 16 GiB/2 GiB segment 全部通过；8 卡 `serve.py` 因 `deep_ep` 强依赖 CANN 9.2.0 与当前驱动存在 HIXL `0x2a` 冲突，采用 `MOONCAKE_PROTOCOL=tcp` 完成全量实测，待镜像 CANN/驱动对齐后 1 行环境变量可切换回 `ascend` |
| 稳态 TTFT 性能画像 | **已量化** | 修掉 `put_batch` 回退后 Cold 延迟大幅下降（4.5k 5.81s→2.55s，10k 11.49s→3.92s）；L1 HBM 缓存稳定提速 **2.07×–3.25×**（1.23s–1.30s）；当前 TCP L2 稳态与 Cold 基本持平（0.94×–1.01×），已定位瓶颈不在 TCP 带宽而在 DeepInfer Hook 读路径与异步同步开销 |

---

## 2. 实测拓扑与配置

### 2.1 推理服务配置（8 卡 `serve.py`）

- 并行配置：`EP_SIZE=8, DATA_PARALLEL_SIZE=8, CP_SIZE=1`
- 批与长度：`MAX_NUM_SEQS=16, MAX_MODEL_LEN=32768, chunked_prefill=True`
- KV Cache 外部存储开关：`ENABLE_EXTERNAL_KVSTORE=1, KVSTORE_L2_BACKEND=mooncake, KVSTORE_L2_MARKERS=0, KVSTORE_DUAL_POOL=1, PD_TRANSFER=off`
- 注入方式：通过 [`hook_shim/sitecustomize.py`](./hook_shim/sitecustomize.py) 零侵入挂载 [`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py) 中的 `DualPoolMooncakeProxy`
- 运行态张量形状（8/8 rank 一致）：
  - Block KV：`block_size=128, grain=128, gpu_blocks_shape=[230610, 114048]`（每块 **114,048 B ≈ 111.4 KiB**）
  - SWA State：`gpu_states_shape=[20, 3059232]`（每状态 **3,059,232 B ≈ 2.92 MiB**）
  - 权重加载耗时：187.6–191.5 s；加载后单卡 HBM：`allocated=48.44 GiB, peak=50.06 GiB`

### 2.2 双池 Mooncake 集群配置（[`small-16g`](./scripts/presets/small_16g.env) 预设，TCP）

- 元数据发现：`P2PHANDSHAKE`，Worker 侧 `global_segment_size=0`（不占用推理进程内存，仅由独立 Store 进程持有 DRAM）
- **Block 池**：Master `172.18.158.71:50151`（Metrics `:9103`），Store Segment `172.18.158.71:18101`（**16 GiB DRAM**），`replica=(mem=1, nof=0)`
- **SWA 池**：Master `172.18.158.71:50251`（Metrics `:9203`），Store Segment `172.18.158.71:18201`（**2 GiB DRAM**），`replica=(mem=1, nof=0)`

---

## 3. 前置阶段（Phase 1 / 2）真机验证汇总

1. **双池 4 阶段冒烟（TCP + Ascend HIXL）**：在容器默认 CANN 9.1.0 下，[`smoke_dual_pool.py`](./scripts/smoke_dual_pool.py) 使用 `--protocol tcp` 与 `--protocol ascend` 均 100% 通过建连、读写、双池隔离与清理验证；16 GiB Block + 2 GiB SWA 双池 Store 在 CANN 9.1.0 `--protocol ascend` 下同样正常注册并就绪。
2. **NPU HBM Host Staging 逐比特校验**：实测 `npu:0` HBM ↔ [`staging.py`](./staging.py) ↔ 双池 Mooncake 往返读写 100% bit-exact。
3. **8 卡离线基线**：`DeepSeek-V4.1-Flash-1017` 配合 `DEEPINFER_ENGRAM_HOST_DIR=/dev/shm/engram_host` 跑通 69 步 decode，单卡 HBM 48.33 GiB。

---

## 4. Phase 3 性能与正确性实测结果

### 4.1 多长度稳态 TTFT 基准（`be92663`，每档 3 轮独立随机前缀）

所有请求以 `stream=True, temperature=0.0, max_tokens=20` 发往预热后的 `DP0 (:18100)`、`DP1 (:18101)`、`DP2 (:18102)`，统计首非空 token 的 TTFT 与精确字段召回：

| 上下文长度 | 轮次 | Cold (DP0) | Hot-L2 (DP1) | Hot-L2 (DP2) | Hot-L1 (DP0) | 精确召回 |
| --- | --- | ---: | ---: | ---: | ---: | :---: |
| **~4.5k**（80 段） | Trial 1（含首桶编译） | 24,036.4 ms | 2,537.6 ms | 2,513.7 ms | 1,239.6 ms | 4/4 |
| | Trial 2 | 2,552.9 ms | 2,984.9 ms | 2,499.8 ms | 1,233.2 ms | 4/4 |
| | Trial 3 | 2,528.8 ms | 2,501.0 ms | 2,928.9 ms | 1,226.1 ms | 4/4 |
| | **中位数** | **2,552.9 ms** | **Hot-L2 合并：2,525.7 ms（1.01×）** | | **1,233.2 ms（2.07×）** | **12/12** |
| **~10k**（180 段） | Trial 1（含首桶编译） | 8,694.1 ms | 4,041.0 ms | 4,327.9 ms | 1,249.0 ms | 4/4 |
| | Trial 2 | 3,915.7 ms | 3,884.5 ms | 4,399.5 ms | 1,247.5 ms | 4/4 |
| | Trial 3 | 3,922.5 ms | 3,883.9 ms | 4,327.5 ms | 1,256.5 ms | 4/4 |
| | **中位数** | **3,922.5 ms** | **Hot-L2 合并：4,184.3 ms（0.94×）** | | **1,249.0 ms（3.14×）** | **12/12** |
| **~16k**（290 段） | Trial 1（含首桶编译） | 45,167.6 ms | 4,212.4 ms | 4,612.7 ms | 5,822.9 ms | 4/4 |
| | Trial 2 | 4,226.7 ms | 4,184.8 ms | 4,676.6 ms | 1,299.7 ms | 4/4 |
| | Trial 3 | 4,217.2 ms | 4,187.4 ms | 4,634.3 ms | 1,283.4 ms | 4/4 |
| | **中位数** | **4,226.7 ms** | **Hot-L2 合并：4,412.5 ms（0.96×）** | | **1,299.7 ms（3.25×）** | **12/12** |

### 4.2 修复 `put_batch` 回退前后对比（`9c4ec1b` 收益量化）

| 长度 | 修复前 Cold（含逐块回退） | 修复后 Cold（`be92663`） | Cold 延迟降幅 | 修复前 Hot-L2 (DP1) | 修复后 Hot-L2 (DP1) |
| --- | ---: | ---: | ---: | ---: | ---: |
| **~4.5k** | 5,814.2 ms | **2,552.9 ms** | **-56.1%**（-3.26 s） | 2,332.6 ms | 2,501.0 ms |
| **~10k** | 11,485.7 ms | **3,922.5 ms** | **-65.8%**（-7.56 s） | 3,723.7 ms | 3,883.9 ms |

### 4.3 L2 读路径瓶颈分析

1. **修复回退消除虚高对比**：修复前观测到的“Hot-L2 相对 Cold 提速 2.49×–3.08×”中，大部分增益实际来自修复前 `DualPoolMooncakeProxy.put_batch()` 返回 `list[int]` 触发 `TypeError` 后回退到数百次串行 `put_start` RPC 所拖慢的 Cold 基线。
2. **A5 MLA Prefill 基线极快**：修复回退后，8 卡 Ascend 950DT 运行 `DeepSeek-V4.1-Flash`（MLA 稀疏结构）的真实 Cold Prefill 非常快——扣除约 1.23–1.30 s 的固定 L1/推理调度开销，4.5k / 10k / 16k 净 prefill 仅约 1.32 s / 2.67 s / 2.93 s。
3. **瓶颈不在 TCP 网络带宽**：16k 上下文的全部 L2 载荷仅约 **17.3 MB**（125 块 × 111.4 KiB + 1 个 2.92 MiB SWA），在本机实测 **~2.0 GiB/s** 的 TCP 吞吐下纯传输不到 **10 ms**；因此当前 Hot-L2（2.5–4.6 s）与 Hot-L1（1.23–1.30 s）之间约 1.3–3.3 s 的差距**并非网络带宽瓶颈**，而是 DeepInfer 侧 L2 读路径（逐粒度拷贝/同步、bounded replay 或与异步保存竞争）所致。
4. **DP1 / DP2 读路径不对称**：Master 指标进一步显示，18 次跨卡 L2 请求（DP1 + DP2 × 9 轮）在 Master 上只产生了 **681 次 Block `get_replica_list`** 与 **9 次 SWA `get_replica_list`**（恰好为 1× 前缀数而非 2×），且 DP2 在 10k / 16k 上稳定比 DP1 慢 ~445 ms，说明 DP1 与 DP2 之间存在 L1.5 `/dev/shm/deepinfer-kvstore` 命中/回填或与 DP0 异步落盘竞态的读路径不对称，值得下一阶段开启 `KVSTORE_DEBUG=1` 做分段打点优化。

---

## 5. 双池指标隔离与驱逐隔离实证

### 5.1 基准结束后的 Master 指标快照（`put_batch unavailable count = 0`）

| 指标 | Block Master（`:9103`） | SWA Master（`:9203`） | 隔离结论 |
| --- | ---: | ---: | --- |
| `master_key_count` | **689** | **16** | `.kv` 与 `.st` 完全分池 |
| `master_batch_put_start_requests_total` | **48** | **0** | 批量写入仅命中 Block 池 |
| `master_batch_put_end_items_total` | **689** | **0** | 零回退批量落盘 |
| `master_put_start_requests_total` | **0** | **48** | 单 key 写入仅命中 SWA 池（32 次为跨卡重复保存同一 SWA 的幂等跳过） |
| `master_get_replica_list_requests_total` | **681** | **9** | 两池读取完全独立 |

### 5.2 16 GiB Block 池满载驱逐隔离实测

保持 8 卡 `serve.py` 在线，通过 `MooncakeDistributedStore.put_from` 以 4 MiB 注册缓冲区向 Block Master（`:50151`）持续写入唯一 `.kv` key（实测稳态写入吞吐 **~2.0 GiB/s**，14.0 GiB 耗时 7.0 s，16.0 GiB 含驱逐总耗时 11.4 s）：

| 阶段 | Block Master（`:9103`） | SWA Master（`:9203`） |
| --- | --- | --- |
| 灌入前 | `key_count=689`, `evictions=0`, `evicted_keys=0`, `evicted_bytes=0` | `key_count=16`, `evictions=0`, `evicted_keys=0`, `evicted_bytes=0` |
| +14.0 GiB（7.0 s） | `key_count=4,275`, `evictions=0` | `key_count=16`, `evictions=0` |
| **+16.0 GiB（11.4 s，4,096 × 4 MiB）** | **`key_count=3,577`, `successful_evictions=3`, `evicted_keys=1,210`, `evicted_bytes=2,263,811,456`（2.11 GiB）** | **`key_count=16`（Δ=0）, `successful_evictions=0`, `evicted_keys=0`, `evicted_bytes=0`** |

结论：Block 池触及 16 GiB 水位并触发 3 轮真实 LRU 驱逐（释放 2.11 GiB / 1,210 key）期间，SWA 池的 16 个常驻状态 key **零驱逐、零丢失、零波动**，完整证明双池隔离设计有效。

---

## 6. 真机暴露的根因修复清单

1. **`f0d19e9` — ACL 上下文初始化、`ASCEND_LOCAL_COMM_RES` 与 LF 换行约束**（[`client.py`](../../backends/mooncake/client.py)、[`store_segment_holder.py`](./scripts/store_segment_holder.py)）：
   - 任何独立调用 `mooncake-transfer-engine-npu` 的进程建连前须先 `torch.npu.set_device(dev)` 初始化 ACL 上下文，避免触发 `EE1001: ctx is NULL`；
   - `protocol=ascend` 下按设备号从 `/etc/hixlep/ub_endpoint_npu_<dev>.json` 加载 `ASCEND_LOCAL_COMM_RES`；
   - 通过仓库 `.gitattributes` 强制脚本与预设文件采用 LF 换行。
2. **`9c4ec1b` — 修复 `DualPoolMooncakeProxy.put_batch()` 返回类型契约**（[`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py)）：
   - DeepInfer `prefix_cache_worker_hook.py` 对 `put_batch` 返回值执行 `int(rc)`；代理原先返回 `list[int]` 触发 `TypeError` 并回退到数百次串行 `put_start`；
   - 统一归约为单个 `int` 状态码（全 0 返回 `0`，否则按入参顺序返回首个非 0 错误码），Cold 延迟降低 56%–66%。
3. **`be92663` — OpenSSL 3 动态库局部 `RTLD_GLOBAL` 预加载**（[`client.py`](../../backends/mooncake/client.py)、[`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py)）：
   - 在 `torch`/`torch_npu` 之后导入 `mooncake.store` 会触发 `libldap.so.2: undefined symbol: EVP_md2, version OPENSSL_3.0.0`，而将系统 `libcrypto.so.3` 写入全局 `LD_PRELOAD` 会破坏 conda Python 的 `_ssl` 模块；
   - 新增 `_preload_openssl_globally()`，仅在 `_ensure_npu_acl_context()` 之后、`from mooncake.store import MooncakeDistributedStore` 之前按 `ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)` 预加载 `/usr/lib64/libcrypto.so.3` 与 `/usr/lib64/libssl.so.3`（目标路径缺失时静默忽略 `OSError`）。

---

## 7. 新昇腾 A5 机器最小化冷启动 Runbook

更换一台新的 8× Ascend 950DT 机器时，按以下最小步骤即可从零拉起并复现完整 Phase 3 评估。

### 7.1 容器启动必要参数

拉起 `deepinfer_a5_v3`（或 CANN 9.3 对齐镜像）时，必须透传 8 张 Davinci 设备、宿主机驱动与 HIXL 端点目录、大共享内存以及宿主机网络/IPC：

```bash
docker run -d --name deepinfer_kv \
  --privileged \
  --net=host \
  --ipc=host \
  --shm-size=128g \
  --device=/dev/davinci0 --device=/dev/davinci1 \
  --device=/dev/davinci2 --device=/dev/davinci3 \
  --device=/dev/davinci4 --device=/dev/davinci5 \
  --device=/dev/davinci6 --device=/dev/davinci7 \
  --device=/dev/davinci_manager \
  --device=/dev/hisi_hdc \
  --device=/dev/devmm_svm \
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver:ro \
  -v /etc/hixlep:/etc/hixlep:ro \
  -v /data/models:/data/models:ro \
  -v /path/to/lake:/workspace/lake \
  registry-cbu.huawei.com/a5/deepinfer:deepinfer_a5_v3 \
  sleep infinity
```

> 若新机采用从零编译路径，先参考 [`deploy/a5-build/README.md`](./deploy/a5-build/README.md) 完成 CANN 9.3 基础镜像编译与上机预检。

### 7.2 宿主机与容器内前置准备

1. **创建 `/dev/shm/engram_host`**：`DeepSeek-V4.1-Flash` 离线/在线服务均依赖 `DEEPINFER_ENGRAM_HOST_DIR=/dev/shm/engram_host`：

```bash
mkdir -p /dev/shm/engram_host
export DEEPINFER_ENGRAM_HOST_DIR=/dev/shm/engram_host
```

2. **确认脚本 LF 换行**：跨 Windows/macOS 同步代码后，先核验 `scripts/` 下全部 `.sh` 与 `.env` 无 CRLF（否则 `bash` 报 `$'\r': command not found`）：

```bash
grep -rn $'\r' /workspace/lake/kvcm/kvcm/engines/deepinfer/scripts/ || echo "LF OK"
```

3. **清理残留 `serve.py` 与 `multiprocessing.spawn` 子进程**：重拉服务前务必连同 `multiprocessing.spawn` 子进程一并清理，否则残留 DP Worker 会继续占住 ~80 GiB/卡 HBM 导致权重加载 OOM：

```bash
pkill -f "serve\.py" 2>/dev/null || true
pkill -f "multiprocessing\.spawn" 2>/dev/null || true
sleep 2
npu-smi info  # 确认 8 卡 HBM 已释放
```

### 7.3 双 CANN（9.1 vs 9.2）冲突说明与 `MOONCAKE_PROTOCOL` 切换

| 镜像/CANN 状态 | 原因与现象 | 推荐协议 |
| --- | --- | --- |
| `deepinfer_a5_v3`（默认 CANN 9.1.0，`deep_ep` 强依赖 `/cann_9.2.0/cann/set_env.sh` 中的 `HcommChannelCreateWithConfig`） | CANN 9.1.0 下 Mooncake `--protocol ascend`（HIXL/UB）4 阶段冒烟与 16 GiB/2 GiB segment 均通过；但在加载 CANN 9.2.0 后与当前宿主机驱动/固件存在 `HixlSyncTransferContext errorCode=0x2a` 冲突，且**严禁混用 9.1.0 `libcann_hixl.so`**（会直接卡死） | `MOONCAKE_PROTOCOL=tcp` |
| CANN 9.2/9.3 与宿主机驱动/固件版本对齐后的镜像（如 `vllm-ascend:v0.34.0rc1-a5` / 自建 CANN 9.3） | HIXL/UB ABI 对齐，无需改任何业务代码 | 仅需把 `PROTOCOL=ascend` / `MOONCAKE_PROTOCOL=ascend` 并确保 `HOST_IP` 为非环回真实 IPv4（且 `/etc/hixlep/ub_endpoint_npu_<dev>.json` 就位） |

> **关键注意事项**：`source /cann_9.2.0/cann/set_env.sh`（或任何 CANN `set_env.sh`）**不可包裹在 `set -eu` 之下**——CANN 官方环境脚本内部会引用未定义变量或返回非零状态导致外层 shell 异常退出，应使用 `set +eu; source ...; set -euo pipefail`。

### 7.4 零侵入双池挂载与必配环境变量

无需修改 DeepInfer 源码，只要将 `hook_shim` 前置到 `PYTHONPATH` 并导出以下环境变量，[`hook_shim/sitecustomize.py`](./hook_shim/sitecustomize.py) 会自动拦截主进程及所有 `multiprocessing.spawn` Worker 中的 `prefix_cache_worker_hook._get_mooncake_client`：

```bash
export HOST_IP=<本机非环回IP>
export KVCM_DIR=/workspace/lake/kvcm

# 1. 非 PD 场景务必关闭 PD_TRANSFER，否则启动期强行初始化未使用的 [PD][p2p] 报 E39999
export PD_TRANSFER=off

# 2. 启用外部双池 Mooncake KV Cache（零侵入 sitecustomize 挂载）
export ENABLE_EXTERNAL_KVSTORE=1
export KVSTORE_L2_BACKEND=mooncake
export KVSTORE_L2_MARKERS=0
export KVSTORE_DUAL_POOL=1
export PYTHONPATH="${KVCM_DIR}/kvcm/engines/deepinfer/hook_shim:${KVCM_DIR}:${PYTHONPATH:-}"

# 3. 双池连接与协议配置（CANN/驱动对齐后仅将 tcp 改为 ascend）
export MOONCAKE_PROTOCOL=tcp
export MOONCAKE_HOST="${HOST_IP}"
export MOONCAKE_BLOCK_MASTER="${HOST_IP}:50151"
export MOONCAKE_BLOCK_META="P2PHANDSHAKE"
export MOONCAKE_SWA_MASTER="${HOST_IP}:50251"
export MOONCAKE_SWA_META="P2PHANDSHAKE"
export MOONCAKE_SEGMENT_BYTES=0
```

**运行时 ACL 与 OpenSSL 3 注意事项**：
- 本仓 [`client.py`](../../backends/mooncake/client.py) 与 [`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py) 已内置 `_ensure_npu_acl_context()` 与 `_preload_openssl_globally()`；
- 编写任何外部压测/诊断脚本直接调用 `mooncake.store` 时，**不要**把 `/usr/lib64/libcrypto.so.3` 写入全局 `LD_PRELOAD`（会破坏 conda Python 的 `_ssl`），而应在 `import torch, torch_npu` 后、`from mooncake.store import MooncakeDistributedStore` 前依次执行：
  1. `torch.npu.set_device(dev)`（建立 ACL 上下文，避免 `EE1001: ctx is NULL`）；
  2. `ctypes.CDLL("/usr/lib64/libcrypto.so.3", mode=ctypes.RTLD_GLOBAL)` 与 `libssl.so.3`（忽略 `OSError`）。

### 7.5 一键复现 Phase 3 全流程

使用 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh) 可一键完成「干净重启双池 + 8 卡 `serve.py` → 4.5k/10k/16k × 3 轮 TTFT 与精确召回基准 → `put_batch` 零回退与双池指标核验 → >16 GiB Block 池灌满驱逐隔离验证」：

```bash
# 先做配置与命令干跑核验（不重启服务、不占 NPU）
HOST_IP=172.18.158.71 \
MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017 \
bash kvcm/kvcm/engines/deepinfer/scripts/eval_a5_phase3.sh --dry-run

# 全量真机执行（CANN 9.2/9.3 驱动对齐后改为 PROTOCOL=ascend 即可）
HOST_IP=172.18.158.71 \
MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017 \
DEEPINFER_DIR=/home/ma-user/AscendCloud/DeepInfer \
PRESET=small-16g \
PROTOCOL=tcp \
bash kvcm/kvcm/engines/deepinfer/scripts/eval_a5_phase3.sh
```

---

## 8. 后续演进建议

1. **L2 读路径性能剖析（高收益）**：在 8 卡在线服务上开启 `KVSTORE_DEBUG=1`，拆解 Hot-L2 的 `probe / get / H2D / bounded_replay` 分段耗时，定位 17.3 MB 载荷在 2.0 GiB/s 传输能力下端到端耗时 ~2.5–3.3 s 以及 DP1 / DP2 路径不对称的根因。
2. **HIXL/UB 切换复测**：在 CANN 与宿主机驱动版本对齐的镜像（如 CANN 9.3.0）上，将 `PROTOCOL=ascend` 复跑 [`eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh)。
3. **主 KV 切 NoF-only SSD**：按 [DESIGN.md](./DESIGN.md) 与 [`scripts/presets/block_nof_ssd.env`](./scripts/presets/block_nof_ssd.env) 推进主 KV 池 NoF-only SSD（`replica_num=0, nof_replica_num=1`）验证，SWA 池继续保持 DRAM。
