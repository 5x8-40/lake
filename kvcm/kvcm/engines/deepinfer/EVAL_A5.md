# DeepInfer 昇腾 A5 8 卡双池 Mooncake KV Cache 评估报告与冷启动手册

- **日期**：2026-12-05（UTC+8）
- **实测环境**：`hyperinstance-46jgn-kzgsg-002-00001`（8× Ascend 950DT / 单卡 96 GiB HBM，2.2 TiB Host RAM，IP `172.18.158.71`）
- **容器与代码基线**：
  - 容器：`deepinfer_kv`（`registry-cbu.huawei.com/a5/deepinfer:deepinfer_a5_v3`）
  - DeepInfer：`/home/ma-user/AscendCloud/DeepInfer`
  - 模型权重：`/data/models/DeepSeek-V4.1-Flash-1017`
  - KVCM 联调分支：`cursor/deepinfer-a5-bringup`（[PR #98](https://github.com/5x8-40/lake/pull/98)），HEAD `dbee046`（含 `9c4ec1b`、`be92663`、`dbee046` 三项真机修复；全量 `kvcm` 单测 **468 passed / 9 skipped**，DeepInfer 单测 **169 passed**，文档链接 0 broken）
- **关联文档**：[双池架构设计](./DESIGN.md)、[实施计划](./PLAN.md)、[双池部署脚本说明](./scripts/README.md)、[A5 源码编译手册](./deploy/a5-build/README.md)、[Phase 3 一键评估脚本](./scripts/eval_a5_phase3.sh)

---

## 1. 总结结论

| 验收维度 | 结果 | 关键证据 |
| --- | --- | --- |
| 8 卡 `serve.py` 零侵入双池拉起 | **通过** | 8 个 DP Worker（`18100`–`18107`）+ Router（`:8000`）全部 `[ExtKVStore] ready=True`，单卡权重常驻 48.44 GiB HBM |
| 跨卡 L2 命中与 TTFT 提速（`dbee046`） | **通过** | 修复上游漏挂 `ext_kvstore_exists` 后，DP1 / DP2 跨卡命中率 **100%**；4.5k / 10k / 16k 跨卡 TTFT 稳定压至 **1.54s–1.76s**，相对 Cold 提速 **1.93×–3.29×**（16k DP1 **3.04×**、DP2 **3.29×**） |
| 双池路由、零回退与零冗余写入 | **通过** | Block Master（`:9103`）`put=0` / `bput=588` / `keys=588` / `get=1,764`（恰好 3×）；SWA Master（`:9203`）`bput=0` / `put=12` / `keys=12` / `get=27`（恰好 3×）；DP1/DP2/DP0 命中后写增量全部为 `0` |
| 长上下文跨卡精确召回 | **通过** | 4.5k / 10k / 16k 三档 × 3 轮 × 4 目标共 **36/36（100%）** 精确命中项目编号与预算字段 |
| 双池驱逐完全隔离 | **通过** | 向 16 GiB Block 池写入 16.0 GiB（~2.0 GiB/s）触发 3 轮驱逐（驱逐 1,210 key / 2.11 GiB），SWA 池全程保持 `key_count=16`、`evictions=0` |
| 传输协议与容器 CANN 结论 | **已定位** | CANN 9.1.0 下 `--protocol ascend`（HIXL/UB）4 阶段冒烟与 16 GiB/2 GiB segment 全部通过；8 卡 `serve.py` 因 `deep_ep` 强依赖 CANN 9.2.0 与当前驱动存在 HIXL `0x2a` 冲突，采用 `MOONCAKE_PROTOCOL=tcp` 完成全量实测，待镜像 CANN/驱动对齐后 1 行环境变量可切换回 `ascend` |

---

## 2. 实测拓扑与配置

### 2.1 推理服务配置（8 卡 `serve.py`）

- 并行配置：`EP_SIZE=8, DATA_PARALLEL_SIZE=8, CP_SIZE=1`
- 批与长度：`MAX_NUM_SEQS=16, MAX_MODEL_LEN=32768, chunked_prefill=True`
- KV Cache 外部存储开关：`ENABLE_EXTERNAL_KVSTORE=1, KVSTORE_L2_BACKEND=mooncake, KVSTORE_L2_MARKERS=0, KVSTORE_DUAL_POOL=1, PD_TRANSFER=off`
- 注入方式：通过 [`hook_shim/sitecustomize.py`](./hook_shim/sitecustomize.py) 零侵入挂载 [`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py) 中的 `DualPoolMooncakeProxy`，并自动补挂上游缺失的 `Worker.ext_kvstore_exists`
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

### 4.1 跨卡 L2 最终基准（`dbee046`，每档 3 轮独立随机前缀）

干净重启双池 Mooncake 集群与 8 卡 `serve.py` 后，所有请求以 `stream=True, temperature=0.0, max_tokens=20` 依次发往 `DP0 (:18100)`（Cold 写 L2）、`DP1 (:18101)`（跨卡 Hot-L2）、`DP2 (:18102)`（跨卡 Hot-L2）和 `DP0 (:18100)`（同卡 Hot-L2，命中本地索引跳过 `exist` RPC），逐请求采集 TTFT、精确召回与 Master 指标增量：

| 上下文长度 | 轮次 | Cold (DP0) | Hot-L2 (DP1) | Hot-L2 (DP2) | Hot-DP0 | 跨卡 Master 增量（单次 DP1/DP2） | 精确召回 |
| --- | --- | ---: | ---: | ---: | ---: | --- | :---: |
| **~4.5k**（80 段，28 块） | Trial 1（含首桶编译） | 36,585.1 ms | 1,670.0 ms | 1,647.4 ms | 1,460.9 ms | Blk `ex+29, get+28, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 2 | 3,040.8 ms | 1,524.2 ms | 1,509.0 ms | 2,216.2 ms | Blk `ex+29, get+28, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 3 | 2,888.9 ms | 1,542.1 ms | 1,574.1 ms | 1,540.6 ms | Blk `ex+29, get+28, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | **中位数** | **3,040.8 ms** | **1,542.1 ms（1.97×）** | **1,574.1 ms（1.93×）** | **1,540.6 ms（1.97×）** | **100% 跨卡命中，0 冗余写** | **12/12** |
| **~10k**（180 段，64 块） | Trial 1（含首桶编译） | 8,602.3 ms | 1,728.7 ms | 1,574.9 ms | 2,387.4 ms | Blk `ex+65, get+64, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 2 | 3,346.2 ms | 1,519.9 ms | 1,674.6 ms | 1,526.1 ms | Blk `ex+65, get+64, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 3 | 3,210.9 ms | 1,656.1 ms | 2,021.9 ms | 1,574.4 ms | Blk `ex+65, get+64, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | **中位数** | **3,346.2 ms** | **1,656.1 ms（2.02×）** | **1,674.6 ms（2.00×）** | **1,574.4 ms（2.13×）** | **100% 跨卡命中，0 冗余写** | **12/12** |
| **~16k**（290 段，104 块） | Trial 1（含首桶编译） | 38,260.0 ms | 1,842.3 ms | 1,652.8 ms | 1,656.4 ms | Blk `ex+105, get+104, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 2 | 5,362.4 ms | 1,762.3 ms | 1,630.9 ms | 1,751.6 ms | Blk `ex+105, get+104, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | Trial 3 | 4,798.1 ms | 1,701.7 ms | 1,570.7 ms | 1,843.6 ms | Blk `ex+105, get+104, bput+0`；SWA `ex+2, get+1, put+0` | 4/4 |
| | **中位数** | **5,362.4 ms** | **1,762.3 ms（3.04×）** | **1,630.9 ms（3.29×）** | **1,751.6 ms（3.06×）** | **100% 跨卡命中，0 冗余写** | **12/12** |

### 4.2 三阶段修复演进对比（从回退与跨卡 miss 到全链路提速）

| 阶段 / Commit | ~4.5k Cold / DP1 / DP2 | ~10k Cold / DP1 / DP2 | ~16k Cold / DP1 / DP2 | 关键发现与收益 |
| --- | --- | --- | --- | --- |
| 初次联调（`put_batch` 回退） | 5,814 ms / 2,333 ms / — | 11,486 ms / 3,724 ms / — | — | `put_batch` 返回 `list[int]` 抛 `TypeError` 回退为串行 `put_start` |
| `be92663`（修 `put_batch` + OpenSSL） | 2,553 ms / 2,501 ms / 2,514 ms（1.01×） | 3,923 ms / 3,885 ms / 4,328 ms（0.94×） | 4,227 ms / 4,187 ms / 4,634 ms（0.96×） | Cold 延迟下降 56%–66%，但暴露出 DP1/DP2 跨卡 L2 实际全 miss（`get_replica_list` 仅 1×） |
| **`dbee046`（补挂 `ext_kvstore_exists`）** | **3,041 ms / 1,542 ms（1.97×） / 1,574 ms（1.93×）** | **3,346 ms / 1,656 ms（2.02×） / 1,675 ms（2.00×）** | **5,362 ms / 1,762 ms（3.04×） / 1,631 ms（3.29×）** | DP1 / DP2 跨卡 100% 命中，延迟与同卡 DP0 持平，Master `get_replica_list` 精确达到 3× |

**关键结论**：
1. 跨卡 `Hot-L2-DP1` 与 `Hot-L2-DP2` 的延迟（1.54s–1.76s）与同卡 `Hot-DP0`（1.54s–1.75s）完全一致，说明通过 Mooncake TCP 拉取 104 块 Block KV（~11.6 MB）+ 1 个 SWA 状态（~2.92 MB）的跨卡网络与反序列化开销极小，远低于重算 prefill 的成本。
2. 4.5k 到 16k 长度增长 3.6× 时，Cold TTFT 从 ~2.9–3.0s 涨至 ~4.8–5.4s，而跨卡 Hot-L2 TTFT 仅从 1.54s 微增至 1.63–1.76s，更长上下文下（如 32k）加速比会继续放大。
3. 此前在 `be92663` 中将第 4 次 DP0 命中（1.23s–1.30s）误判为“L1 HBM 命中”，经逐请求 Master 埋点证实其实同样走了 Mooncake L2 读取（`get_replica_list` 完整递增，仅因 DP0 本地 `_entries` 命中而跳过了 `exists_fn`）。

---

## 5. 双池指标隔离与驱逐隔离实证

### 5.1 跨卡基准结束后的 Master 精确账本（`dbee046`）

本次 3 档 × 3 轮共写入 `3 × (28 + 64 + 104) = 588` 个 Block key 与 `3 × (1 + 1 + 2) = 12` 个 SWA key（16k 每轮产生 2 个 SWA checkpoint）：

| 指标 | Block Master（`:9103`） | SWA Master（`:9203`） | 理论精确值与结论 |
| --- | ---: | ---: | --- |
| `master_key_count` | **588** | **12** | 精确等于 `3×(28+64+104)` 与 `3×(1+1+2)`，完全分池 |
| `master_batch_put_end_items_total` | **588** | **0** | 批量写 100% 进 Block 池，DP1/DP2/DP0 命中后零重复写 |
| `master_put_start_requests_total` | **0** | **12** | 单 key 写 100% 进 SWA 池，零 `put_batch` 回退 |
| `master_get_replica_list_requests_total` | **1,764** | **27** | 精确等于 `3 × 588` 与 `9 × 3`，3 次热请求 100% 跨卡命中 |
| `master_*exist*_requests_total` | **1,791** | **36** | 精确等于 `9×(29+65+105)` 与 `9×2×2`（Cold+DP1+DP2 查询，DP0 走本地索引跳过） |

### 5.2 16 GiB Block 池满载驱逐隔离实测

保持 8 卡 `serve.py` 在线，通过 `MooncakeDistributedStore.put_from` 以 4 MiB 注册缓冲区向 Block Master（`:50151`）持续写入唯一 `.kv` key（实测稳态写入吞吐 **~2.0 GiB/s**，14.0 GiB 耗时 7.0 s，16.0 GiB 含驱逐总耗时 11.4 s）：

| 阶段 | Block Master（`:9103`） | SWA Master（`:9203`） |
| --- | --- | --- |
| 灌入前 | `key_count=689`, `evictions=0`, `evicted_keys=0`, `evicted_bytes=0` | `key_count=16`, `evictions=0`, `evicted_keys=0`, `evicted_bytes=0` |
| +14.0 GiB（7.0 s） | `key_count=4,275`, `evictions=0` | `key_count=16`, `evictions=0` |
| **+16.0 GiB（11.4 s，4,096 × 4 MiB）** | **`key_count=3,577`, `successful_evictions=3`, `evicted_keys=1,210`, `evicted_bytes=2,263,811,456`（2.11 GiB）** | **`key_count=16`（Δ=0）, `successful_evictions=0`, `evicted_keys=0`, `evicted_bytes=0`** |

结论：Block 池触及 16 GiB 水位并触发 3 轮真实 LRU 驱逐（释放 2.11 GiB / 1,210 key）期间，SWA 池常驻状态 key **零驱逐、零丢失、零波动**，完整证明双池隔离设计有效。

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
4. **`dbee046` — 零侵入补挂上游漏注册的 `ext_kvstore_exists` 并加固 `batch_is_exist` 返回值**（[`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py)）：
   - **上游根因**：`/home/ma-user/AscendCloud/DeepInfer/prefix_cache_worker_hook.py:442` 定义了 `ext_kvstore_exists(self, keys)`，但第 `1068–1073` 行的 `attach_worker_prefix_hooks(cls)` 只注册了 5 个方法，漏写了 `setattr(cls, "ext_kvstore_exists", ext_kvstore_exists)`。结果 `serve.py:446` 调用 `self.engine._run_workers("ext_kvstore_exists", keys=keys)` 时每次都抛 `AttributeError`，并被 `external_kvstore.py:110` 的 `except Exception: flags = []` 静默吞掉，导致跨 DP rank 的 L2 查找全部退回 Cold 重算；
   - **零侵入修复**：在 `serve_dual_pool_hook.py` 中幂等包装 `attach_worker_prefix_hooks(cls)` 并在原函数执行后补挂 `ext_kvstore_exists`（同时对已在 `sys.modules` 中的 `deepinfer.worker.base.WorkerBase` / `deepinfer.worker.worker.Worker` 立即回补）；在 `DualPoolMooncakeProxy.batch_is_exist()` 中将负数错误码计入 `exists_errors` 并规范为 `0`，避免上游 `[bool(h) for h in hits]` 将负数错误码误判为命中。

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

无需修改 DeepInfer 源码，只要将 `hook_shim` 前置到 `PYTHONPATH` 并导出以下环境变量，[`hook_shim/sitecustomize.py`](./hook_shim/sitecustomize.py) 会自动拦截主进程及所有 `multiprocessing.spawn` Worker 中的 `prefix_cache_worker_hook._get_mooncake_client`，并自动补挂上游缺失的 `Worker.ext_kvstore_exists`：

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

使用 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh) 可一键完成「干净重启双池 + 8 卡 `serve.py` → 4.5k/10k/16k × 3 轮 TTFT、精确召回与逐请求双池 Master 增量基准 → `put_batch` 零回退与双池指标核验 → >16 GiB Block 池灌满驱逐隔离验证」：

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

1. **上游 DeepInfer 修复反馈**：将 `prefix_cache_worker_hook.py:1068` 漏挂 `ext_kvstore_exists` 的缺陷同步反馈给 DeepInfer 上游；在此之前，[`serve_dual_pool_hook.py`](./serve_dual_pool_hook.py)（`dbee046`）已实现零侵入自动兜底，不依赖改上游源码。
2. **HIXL/UB 切换复测**：在 CANN 与宿主机驱动版本对齐的新机器/镜像（如 CANN 9.3.0 / `vllm-ascend:v0.34.0rc1-a5`）上，使用 [`eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh) 将 `PROTOCOL=ascend` 一键复测。
3. **主 KV 切 NoF-only SSD**：按 [DESIGN.md](./DESIGN.md) 与 [`scripts/presets/block_nof_ssd.env`](./scripts/presets/block_nof_ssd.env) 推进主 KV 池 NoF-only SSD（`replica_num=0, nof_replica_num=1`）验证，SWA 池继续保持 DRAM。
