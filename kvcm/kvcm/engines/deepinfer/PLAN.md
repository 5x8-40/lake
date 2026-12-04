# DeepInfer 昇腾 A5 KV Cache 适配实施计划

以[已确认设计](./DESIGN.md)和 [PR #93](https://github.com/5x8-40/lake/pull/93)中的骨架为起点，适配官方 DeepInfer（`3rdparty/deepinfer@68f0edb`）。单机 PoC 用两套独立的 Mooncake Store 管理 block KV 和 SWA KV，均用 DRAM；近期验证主 KV 切到 NoF-only，SWA 保持 DRAM。[架构主图](./deepinfer.svg)展示演进形态，不代表 PoC 已有 NDS 或 KVCM。计划不涉及 PD 分离。

8 卡昇腾 A5 真机实测数据、驱逐隔离实证与新机冷启动 Runbook 见 [A5 评估报告与冷启动手册](./EVAL_A5.md)（可复现一键脚本见 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh)）。

## 阶段总览

| 阶段 | 目标 | 硬件前提 | 启动条件 |
|---|---|---|---|
| Phase 0：设计收口 | PR 检查通过、评审定稿并合入 | 无 | 已进入评审 |
| Phase 1：无 A5 并行开发 | 双池逻辑、Mooncake 后端、DeepInfer 薄适配、A5 构建工具四条线并行 | 普通 Linux；现有 A2 可选，用于双池联调 | 不必等 A5 到位 |
| Phase 2：A5 单卡编译与冒烟 | 源码构建、真实 NPU ↔ host staging、双池冒烟 | 1× Ascend 950DT，建议预留 32–64 GiB 主机 DRAM | A5 单卡到位，构建与冒烟脚本可用 |
| Phase 3：8 卡 A5 端到端与性能评估 | 完整 V4.1-Flash 验证、TTFT P99 压测、后续演进结论 | 8× Ascend 950DT，建议预留 ≥256 GiB 主机 DRAM | 单卡冒烟通过，8 卡环境与真实权重就绪 |

表中的主机 DRAM 是联调预留，不是 DeepInfer 官方最低要求；在 A5 上记录实际峰值后再校准。

## 各阶段明细与验收标准

### Phase 0：设计收口

- 在 [PR #93](https://github.com/5x8-40/lake/pull/93) 中复核本计划、`kvcm/kvcm/engines/deepinfer/` 的目录与 [`store.py`](./store.py) 命名，以及仅复用 `StoreClient` 连接封装的边界。
- 验收：`docs-check` 和 `build / kvcm` 通过，设计评审完成后合入 `main`。

### Phase 1：无 A5 并行开发

#### 1A. 双池核心逻辑与离线单测

- 以 [`store.py`](./store.py) 的存储接口为边界，实现 block/SWA key 编码、`layout-id` 隔离和跨用户前缀共享。引擎适配层按 `C = ((L - 1) // 128) * 128` 计算 prefill checkpoint，仅在最后一个 chunk 且 `C >= 128` 时保存。
- 并行探测 block 前缀和候选 SWA checkpoint，并行读取已定位的 payload 或在加载 block 时预取 SWA；先限制在途量，再按最终有效 block 前缀及 shard 完整性提交匹配的 SWA。
- 对齐三种恢复行为：block 命中但 SWA miss 时，重放命中末尾 128 token，再处理未命中后缀，不覆盖已命中 block；只有 SWA 命中不复用；单副本失效且不能安全恢复时走正常重算路径。
- 验收：用 `FakeBackend` 在无 NPU CI 上通过 CPU 单测，覆盖边界长度、并发读写、SWA 先返回但无有效 block、预取锚点不匹配、途中淘汰与超时后安全回收。

#### 1B. Mooncake 双池后端与部署脚本

- 实现 `MooncakeStorageBackend`。若复用现有代码，只取 [`client.py`](../../backends/mooncake/client.py) 的 `StoreClient.connect` / `close`，不接 kvcm daemon、Ledger 或 `KvOps`；worker 每池独立配置 `global_segment_size >= 0`，默认 `0`。内存富余且允许 worker 退出使本机副本失效时，可向该 DRAM 池贡献本地 segment。
- 为两池提供独立 Master、Store Service、端口、额度的启停脚本与配置模板。TE 发现默认 `P2PHANDSHAKE`；若用 etcd / Redis / HTTP metadata server 做集中 segment/handshake 发现，验证实例或命名空间隔离。
- 验收：在无 NPU Linux 或现有 A2 上起真实双池（1 GiB/池），验证并发 `put` / `get`、按池淘汰与单池 Master 失联后的重算路径，不让缓存故障导致进程崩溃。
- 为主 KV 准备独立 NoF-only 配置：构建启用 `USE_NOF`，`MountNoFSegment`，Put 使用 `replica_num=0`、`nof_replica_num=1`。不挂内存 segment。SWA 池仍挂内存。切换前验证 host staging 可用，确认主 KV 副本类型是 `NOF_SSD`。

#### 1C. DeepInfer 读写薄适配与 host staging

- 对接固定版本的官方写侧 hook（`pe_prepare_save_kvcache` / `pe_do_save_kvcache` / `do_save_kvcache`）；读侧从 `LLMEngine.add_request(enqueue=False)` 和 `Scheduler.try_allocate_seq` 的公开接口切入，按[设计](./DESIGN.md) §1.2 验证调度前的接入时机与状态交接。
- 按引擎分配的原生页和 shard 管理 host staging 与 DMA 完成事件；host TCP 只是最简功能基线，跨机目标是 RDMA（RoCE / IB 或昇腾 HIXL，按适用能力）。参考[设计](./DESIGN.md) §3、§8 的现有 connector 和 DeepInfer PR #144/#216/#214，PD 路径不接入。
- 验收：用合成或 mock tensor 跑通写入、后续请求命中、仅 block 命中时的有界重放，以及清空缓存后的正常重算。

#### 1D. A5 构建脚本与补丁准备

- 准备可在干净 venv/容器里执行的构建脚本；基线为 CANN 9.3、Python 3.12、GCC 13/14、`triton==3.7.1` 与 `mooncake-transfer-engine-npu==0.3.14.post1`，镜像选择按[设计](./DESIGN.md) §1.1。
- 准备仅在目标环境复现问题时采用的补丁清单：`bisheng`（Clang 15）与 GCC C++20 `libstdc++` 兼容、`DG_BISHENG_*` 环境变量、`build_shmem.sh` 的 `ld.lld` 问题、28/32 核 950DT 变体、`WHEEL_DIR` 绝对路径和准确传播构建失败。没有在真机验证前不把补丁当作已确认修复，也不直接改上游 submodule。
- 验收：构建脚本与补丁清单通过审阅，可在 Phase 2 执行并诊断失败。

### Phase 2：A5 单卡编译与合成张量冒烟

- 硬件：1× Ascend 950DT，32–64 GiB 主机 DRAM；同机还要源码编译时按预算上限准备。
- 按 1D 脚本编译并导入 DeepInfer，验证固定版 Mooncake NPU 客户端。用合成张量覆盖真实 NPU HBM ↔ host DRAM staging、每池 1 GiB 的读写及淘汰；不要求单卡加载完整 checkpoint。
- 验收：构建产物可导入，双池功能冒烟通过；重复运行和关闭 client 不出现崩溃或持续内存增长。

### Phase 3：8 卡 A5 端到端验证与性能评估

- 硬件：8× Ascend 950DT（EP8 × CP1），建议预留 ≥256 GiB 主机 DRAM。双池可与计算同机；如需验证多机池化，可用现有 A2 或普通 Linux 主机挂外部 DRAM segment。
- 加载完整 V4.1-Flash 权重，验证冷缓存写入、跨用户前缀共享、双池命中、仅 block 命中时的有界重放、Store Service 或 Master 故障后的重算。对照无外部缓存基线比较 logits/输出，按模型容差验收并检查重放不改写已命中的 block；如需复现官方 PPL 回归，再补 16 卡 EP16/CP8/DP2。
- 小规模压测从 block 16–64 GiB、SWA 2–4 GiB 起，按介质独立预算（NoF-only 下 block 计 SSD）。记录 TTFT P50/P99、DMA、Store I/O、重放分段耗时及命中率；多机时验证目标 RDMA 与两池争用。
- 验收：端到端功能与精度通过，产出性能基线；切 NoF-only 前验证 SSD ↔ host staging ↔ NPU 数据与故障路径。根据数据分别评估 DRAM ↔ HBM 直传和 NoF SSD ↔ NPU 的 NDS；用 A5 实机 CANN/驱动/Mooncake 验证，不把 NVIDIA `nvmeof_transport` + `cuFile` 当作昇腾支持证明。
- **阶段进展（2026-12-04）**：8 卡 Ascend 950DT（`DeepSeek-V4.1-Flash-1017` + `small-16g` 双 DRAM 池）Phase 3 端到端评估与 16 GiB 驱逐隔离验证已完成，详细数据与新机冷启动 Runbook 见 [EVAL_A5.md](./EVAL_A5.md)，一键复现脚本见 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh)。
- 后续两套 Master 可向上接 KVCM 做生命周期、冷热及碎片管理，KVCM 不搬运字节，不把其运行时接进客户端。MemCache 替换、3FS 和客户端 bridge 均不在首版交付内。

## 关键风险与前置依赖

| 风险或依赖 | 影响 | 应对 |
|---|---|---|
| A5 硬件尚未到位 | 阻塞 Phase 2/3 真机验证 | 先在 CPU/A2 开发和验证 Phase 1，不把这部分当作 A5 验收。 |
| CANN 9.3、GCC、`bisheng` 或驱动 ABI 不匹配 | 可能阻塞编译、导入或首个请求 | 先验证干净构建环境与依赖，记录实际编译器和已加载的库；仅在复现问题时验证相应补丁。 |
| 并行的 PD 分离适配线 | 以后可能影响引擎生命周期或传输边界 | 本计划不处理 PD 分离；保持引擎适配层薄，并与 `StorageBackend` 分离。 |
| staging 拷贝、跨机传输或 NoF I/O 推高 TTFT 尾延迟 | 大并发长上下文下可能抵消缓存收益 | TCP 仅作基线；按 Phase 3 的分段数据选择 RDMA、HBM 直传或 NDS 的验证投入。 |
