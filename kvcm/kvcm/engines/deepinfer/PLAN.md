# DeepInfer 昇腾 A5 KV Cache 适配实施计划

先在单机跑通主 KV 和 SWA 两个 DRAM 池，再验证主 KV 改用 NoF SSD。DeepInfer 固定为 `3rdparty/deepinfer@68f0edb`，不改 PD 分离。架构和读写规则见 [DESIGN.md](./DESIGN.md)。

8 卡昇腾 A5 真机实测数据、驱逐隔离实证与新机冷启动 Runbook 见 [EVAL_A5.md](./EVAL_A5.md)（可复现一键脚本见 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh)）。

## 阶段总览

| 阶段 | 做什么 | 需要什么 |
|---|---|---|
| 0. 设计评审 | 确认目录和分工 | 无硬件要求 |
| 1. 开发和离线测试 | 双池、引擎适配和构建脚本并行准备 | 普通 Linux；也可在现有 A2 上起双池 |
| 2. A5 单卡冒烟 | 源码编译，合成张量读写双池 | 1× Ascend 950DT，预留 32–64 GiB 主机 DRAM |
| 3. A5 端到端 | 跑 V4.1-Flash，测精度和延迟 | 8× Ascend 950DT，完整权重，预留 ≥256 GiB 主机 DRAM |

主机 DRAM 是联调预算，不是官方最低配置。上机时记实际峰值。

## 各阶段明细与验收标准

### Phase 0：设计收口

在 [PR #93](https://github.com/5x8-40/lake/pull/93) 确认设计和 [`store.py`](./store.py) 接口。评审、`docs-check` 和 `build / kvcm` 通过后合入。

### Phase 1：无 A5 并行开发

#### 1A. 双池核心逻辑与离线单测

- 实现 block/SWA key、`layout-id` 和跨用户前缀共享。checkpoint 对齐和命中处理按 [设计 §1.2](./DESIGN.md)。
- 用 `FakeBackend` 写 CPU 测试：两池并发读、SWA 先到但 block 不全、checkpoint 不匹配、读到一半被淘汰、超时后再回收 buffer。测 SWA miss 时只重放命中末尾 128 token 和未命中后缀，不覆盖已命中的 block。

#### 1B. Mooncake 双池后端与部署脚本

- 实现 `MooncakeStorageBackend`。连接代码可借用 [`StoreClient.connect` / `close`](../../backends/mooncake/client.py)。worker 直接读写 Mooncake，不走 kvcm。默认 `global_segment_size=0`，允许按池配置本机 DRAM 容量。
- 给每个池起一个 `mooncake_master` 和一个挂 DRAM 的 `mooncake_client`，单副本、每池 1 GiB、监听端口独立。默认用 `P2PHANDSHAKE`；若改用 HTTP/etcd/Redis 存放传输地址，按 [设计 §2.2](./DESIGN.md) 验证不串池。
- 在 Linux 或 A2 上测并发读写、单池淘汰、断开一个 Master 后的重算。另备主 KV 的 `USE_NOF` 构建和只挂 NoF SSD 的配置，先不切。

#### 1C. DeepInfer 读写薄适配与 host staging

- 写侧挂 `pe_prepare_save_kvcache`、`pe_do_save_kvcache` 和 `do_save_kvcache`。在 `LLMEngine.add_request(enqueue=False)` 和 `Scheduler.try_allocate_seq` 附近验证读回与调度的先后顺序。
- 按原生页和 shard 搬运，等 DMA 完成才交给调度器。先用 mock tensor 测写入、命中、重放和清空重算；上机后再测真实 HBM。

#### 1D. A5 构建脚本与补丁准备

- 准备干净 venv/容器构建脚本：CANN 9.3、Python 3.12、GCC 13/14、`triton==3.7.1`、`mooncake-transfer-engine-npu==0.3.14.post1`。镜像见 [设计 §1.1](./DESIGN.md)。
- 备查：`bisheng`（Clang 15）与 GCC C++20 `libstdc++`、`DG_BISHENG_*`、`build_shmem.sh` 的 `ld.lld`、28/32 核 950DT、`WHEEL_DIR` 绝对路径及构建退出码。有复现再打补丁，不直接改 submodule。

### Phase 2：A5 单卡编译与合成张量冒烟

同机编译时按 DRAM 预算上限准备。编译、导入 DeepInfer，使用合成张量测 HBM ↔ host DMA 和两个池的读写、淘汰；TCP 足够做这轮测试。不加载完整模型。反复启停 client，检查崩溃和持续内存增长。

### Phase 3：8 卡 A5 端到端验证与性能评估

- 用 EP8 × CP1 跑完整 V4.1-Flash。测冷缓存写入、跨用户前缀命中、只命中 block 时的重放、存储进程或 Master 停止后的重算。和关闭缓存时的 logits/输出比，确认重放不改已有 block。要复跑官方 PPL 再用 16 卡 EP16/CP8/DP2。
- 压测从主 KV 16–64 GiB、SWA 2–4 GiB 起，记录命中率、TTFT P50/P99、ITL 和 DMA、存储 I/O、重放的分段耗时。多机可加 A2 或 Linux DRAM 节点，测 RDMA 和两池争用。
- 主 KV 切 SSD 前，确认副本类型是 `NOF_SSD`，用 host buffer 验证读写和故障重算。DRAM ↔ HBM 直传和 NoF SSD ↔ NPU 的 NDS 分开评估，按实测收益决定是否做。
- 8 卡 Ascend 950DT（`DeepSeek-V4.1-Flash-1017` + `small-16g` 双 DRAM 池）Phase 3 端到端评估与 16 GiB 驱逐隔离验证记录见 [EVAL_A5.md](./EVAL_A5.md)，一键复现脚本见 [`scripts/eval_a5_phase3.sh`](./scripts/eval_a5_phase3.sh)。

MemCache、3FS 和 KVCM 接入不在这次交付里。以后若接 KVCM，从两套 Master 接，不改 worker 读写。
