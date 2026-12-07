# DeepInfer 引擎侧 KV 适配

本 PR 只有设计和 Python 骨架，尚未接入 DeepInfer，也未在 A5 上运行。上机步骤见 [实施计划](./PLAN.md)。

## 1. 目标与架构

面向昇腾 A5（Ascend 950），使用官方 [DeepInfer `68f0edb`](https://github.com/deepseek-ai/DeepInfer/tree/68f0edbe7f273b2465303b014a5b763b0d3643df) 和 V4.1-Flash 的模型、并行配置。分页的主 KV（下文称 block KV）和 sliding window attention 的窗口状态（SWA KV）各用一个 Mooncake Store 池。单机先用两个 DRAM 池；接下来验证主 KV 只用 NoF SSD、SWA 继续用 DRAM。官方生产存储没有完整公开，本方案不依赖其 SSD/3FS connector 或数据格式。3FS、PD 分离和 lake 主线不在本次改动范围内。

![DeepInfer 双池](deepinfer.svg)

图画的是主 KV 改用 NoF SSD 之后的部署。NDS 和 KVCM 是后续工作（见 §3、§4）。图源：[deepinfer.excalidraw](deepinfer.excalidraw)；[在线原稿](https://excalidraw.com/#json=ZURj9Vdm1RfvshzZynm5x,pAtNQITMmMoDh6c4UgapPw)。

### 1.1 运行与构建基线

1. 先用 [`quay.io/ascend/vllm-ascend:v0.34.0rc1-a5`](https://quay.io/repository/ascend/vllm-ascend?tab=tags) 检查 A5 驱动和 Mooncake 读写。这个 [A5 镜像](https://github.com/vllm-project/vllm-ascend/blob/v0.34.0rc1/Dockerfile.a5) 带 CANN 9.3.0、Python 3.12、Mooncake NPU `0.3.14.post1`，不带 DeepInfer。
2. 按官方[源码构建说明](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/README.md#build-from-source)，在 aarch64 Linux、GCC ≥ 13、CANN 9.3 和干净的 Python 3.12 venv 中执行 `DEEPINFER_ACCELERATOR=ascend ./build.sh`。保持官方依赖版本，先确保无外部缓存也能推理。
3. 如遇依赖冲突，从纯 CANN 镜像自建，安装 [`mooncake-transfer-engine-npu==0.3.14.post1`](https://pypi.org/project/mooncake-transfer-engine-npu/0.3.14.post1/#files)。优先用 A5 Dockerfile 的 `swr.cn-north-12.myhuaweicloud.com/atlas_inference/cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12`；[`quay.io/ascend/cann:9.3.0-beta.1-950-ubuntu22.04-py3.12-devel`](https://quay.io/repository/ascend/cann?tab=tags) 是不同的 beta 构建。

### 1.2 DeepInfer hook、布局与恢复契约

- **写入**：复用 `LLMEngine::pe_prepare_save_kvcache`、`pe_do_save_kvcache` 和 `do_save_kvcache`。只读计算已完成的 buffer。block 每页对应 **128 个逻辑 token**，按引擎实际分配的 layer/shard 原样保存。
- **SWA checkpoint**：只在最后一个 prefill chunk 保存，位置为 `C = ((L - 1) // 128) * 128`（`L` 是完整序列长度，`C < 128` 不存）。请求结束时用最新已完成的 decode state 及其对齐位置，不用当前 ring 尾指针。按官方 `StateBlock` 的有效区间和 ring 顺序读写。128 是 token 对齐单位，不是对象大小。
- **读取**：按请求前缀和官方命中上限找候选 SWA checkpoint。两池可以同时查、同时读；不用等 block 读完才查 SWA。限制在途读和暂存内存。调度前找出最长连续且所有所需 shard 齐备的 block 前缀，只用与该前缀匹配、校验通过的 SWA；其余预取结果丢弃。调度器仍决定恢复长度、slot 和重放位置。

| 读取结果 | 恢复方式 |
|---|---|
| block 前缀与匹配的 SWA checkpoint 都就绪 | 恢复二者，按官方规则处理未命中后缀。 |
| block 命中，SWA miss（含被淘汰） | 采用官方 encoder **bounded replay**：将计算起点回退到命中前缀末尾 128 token 的起点，按官方截断窗口重放该段并接着处理未命中后缀；仅重建重放段的 SWA，不重算或覆盖已命中的 block KV。 |
| 只有 SWA 命中，或没有可用的 block 前缀 | 不单独复用 SWA，按无外部缓存路径正常重算。 |

例如，若按官方上限选出的有效 block 前缀长度为 512，SWA miss 时重放 `[384, 512)`，再处理从 512 开始的未命中后缀；`[0, 512)` 已命中的 block 不被覆盖。bounded replay 截断窗口，是官方近似路径；不能预先承诺与无缓存基线逐位一致。

## 2. 两个 Mooncake 池怎么部署

| | 主 KV 池 | SWA 池 |
|---|---|---|
| 分配和查副本 | 一套 `mooncake_master`，只管主 KV | 另一套 `mooncake_master`，只管 SWA |
| 存数据 | 单机测试先挂 DRAM；验证后可只挂 NoF SSD | 只挂 DRAM |
| 运行参数 | 独立 RPC、管理与监控端口；单副本，不开 Master HA | 独立 RPC、管理与监控端口；单副本，不开 Master HA |

### 2.1 谁存数据，谁给地址

- **`mooncake_master` 管对象目录和空间。** 读 `get(key)` 时，Store client 先向 `master_server_address` 指向的 Master 调 `GetReplicaList`。Master 返回可读副本所在的 segment，以及地址、长度等信息，不读写 KV 字节。写入时也是先向 Master 申请空间，再写数据。
- **挂 segment 的进程才提供容量。** DRAM 池可单独起一个 `mooncake_client`，它分配一块内存，向对应 Master 注册。所谓 DRAM 存储节点，就是跑这个进程的机器。DeepInfer worker 也能用自己的 Store client 挂 DRAM：每池的 `global_segment_size` 默认是 `0`，只读写池内已有容量；宿主机内存有余、且允许 worker 退出时丢掉本机副本，才设成正值（字节）。单独挂载的 DRAM 不随推理 worker 重启而消失。
- **NoF SSD 挂的是远端 NVMe 容量，不是一个叫 `Store Service` 的程序。** 主 KV 的 Master 通过 `MountNoFSegment` 注册 NVMe-oF target 上的一段空间。启用 `USE_NOF`，写入时设 `replica_num=0`、`nof_replica_num=1`，主 KV 只分配 SSD 副本，不挂 DRAM。Mooncake 这条 Store 路径由 client 用 SPDK 打开 NVMe-oF target；切换前要验证 A5 构建能用 host buffer 读写（见 §4）。

### 2.2 找到副本后，Transfer Engine 怎么连

以**读取 DRAM 副本**为例：Master 返回的副本描述带有传输端点名。Store client 把这个名字交给 Transfer Engine 的 `openSegment`；Transfer Engine 再取得对端的连接信息。RDMA 下会用到对端网卡和注册内存的信息，握手由两端完成。Master 指出**去哪读**，Transfer Engine 处理**怎么连、怎么搬**。

`metadata_server` 配的是后一步，不是 Master 的地址，也不决定 TCP 还是 RDMA：

- `P2PHANDSHAKE`：默认值。两端直接交换传输信息，不另起目录服务。
- HTTP、etcd 或 Redis：如果所用构建支持，可用这类服务存放 segment 和握手地址，两端查到地址后仍直接握手。例如，可给每个 Master 打开 `--enable_http_metadata_server`，给它们不同的 `--http_metadata_server_port`，各池的 client 填对应的 `http://host:port/metadata`。HTTP 服务虽然可以和 Master 在同一个进程里，它和对象查询 RPC 是两回事。

两个池优先各用一个目录实例。如果共用实例，先确认传输元数据有不同前缀。否则相同的 segment 名或端点名会落到同一个键，可能注册失败或连错地址。Master 地址不同并不能避免这个问题。`MC_METADATA_CLUSTER_ID` 是进程环境变量，不能用它给同进程的两个 client 分别配 ID。

**vLLM 的做法相同。** 本仓库的 [vLLM-Ascend 启动脚本](../../../demo/cluster/start_worker.sh) 给 `AscendStoreConnector`（`backend=mooncake`）同时配 `master_server_address` 和 `metadata_server: P2PHANDSHAKE`。vLLM-Ascend 的 [`MooncakeBackend._setup_store`](https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/backend/mooncake_backend.py) 把配置交给 `MooncakeDistributedStore`。上游 vLLM 的 `MooncakeStoreConnector` 在自行创建 Store 客户端的模式下，也通过 [`setup_mooncake_store`](https://github.com/vllm-project/vllm/blob/main/vllm/distributed/mooncake_store.py) 传入这两项。connector 不另做一套查副本或端点发现。

骨架每池配置 `master_address`（对应 Mooncake 的 `master_server_address`）、`metadata_server` 和 `segment_bytes`（存储进程的 DRAM 容量，默认 1 GiB，不是 worker 的临时缓冲）。部署时检查 client 和 segment 都接到了正确的 Master。同机两个池使用不同的监听地址，分别限制缓冲区和并发 I/O；它们仍会争用主机内存带宽和网卡。单副本丢失就按 miss 处理；Master 连不上就跳过该池。

## 3. worker 直接读写 Mooncake

主 KV 和 SWA 各用一个 `StorageBackend`，调用 `put`、`get_into`、`exists`，以后可分别换实现。接口收连续的 host buffer。`get_into` 读完整才返回 `True`，确认不存在才返回 `False`；超时、短读或 I/O 失败都抛错，调用方不读目标 buffer。调用返回或抛错后，backend 不得继续访问调用方的 buffer：先等 native I/O 结束，或者一开始用自有 buffer。`exists` 可能续租，但不能代替实际读。[`store.py`](store.py) 里的 `MooncakeDramStore` 暂未连 Store，调用会抛 `NotImplementedError`。

DeepInfer worker 通过 Mooncake 直接读写 DRAM 存储节点或 NoF SSD，首版不经过 kvcm daemon，不在 Ledger 记账，也不调用 `KvOps`。现有 [`StoreClient`](../../backends/mooncake/client.py) 只考虑借用 `connect` 和 `close`；两个池分别建连接。引擎的保存 hook、加载和设备内存注册可参考 §8。

以后需要 KVCM 管生命周期、冷热或碎片时，从主 KV 和 SWA 各自的 `mooncake_master` 接入。worker 的读写路径不变。

## 4. A5 NPU HBM ↔ DRAM / NoF SSD

- **怎么搬**：HBM 与 host buffer 间用 DMA。DRAM 池跨机优先验证 RDMA（RoCE / IB 或昇腾 HIXL 的 RDMA 路径），可以先搬 host buffer，不必直读 HBM。TCP 只用来单机冒烟，或在没有 RDMA 时使用。
- **写入**：等计算 stream 的 event，再把需要的页和 shard 从 HBM 拷到 pinned host buffer。D2H 完成后再写 Store，可用 bytes API，也可注册 buffer 后用 `put_from` / `batch_put_from`。一次写成功只说明这个对象可读。
- **读回**：读到 host buffer（注册后可用 `get_into` / `batch_get_into`）。核对长度、布局、checkpoint 和 shard，再做 H2D，放到本轮分配的 HBM slot。等所需的 H2D 全部完成，才更新 block table 和窗口状态。超时、短读、布局不符单独计数；没有可用状态就按 §1.2 重放或重算。
- **缓冲区**：按 NUMA 放置，限制总大小。分别验证 NPU DMA 和 Mooncake 内存注册。超时不等于 I/O 停止；等计算、DMA 和 native I/O 都结束，再复用 buffer 或注销内存。关 client 时先停提交，再等在途请求结束。
- **直传**：如果 staging 拉高 TTFT P99，再测 DRAM ↔ HBM 直传（CANN/HIXL、ACL context、注册和对齐）。NoF SSD 首先验证 SPDK 的 host-buffer 路径，包括地址、偏移和长度对齐；后续单独评估 **NDS（NPU Direct Storage）**，看能否绕过应用的 host buffer。Mooncake 另有面向 NVIDIA GDS 的 `nvmeof_transport` / `cuFile`，不能拿它推断 A5 支持 NDS。用 A5 实机核对 CANN、驱动和 Mooncake 构建，测数据正确性、出错后的重算和尾延迟。不启用 A3 专用 FabricMem。

## 5. Key、淘汰与容量

- **Key**：由 DeepInfer 生成，逻辑结构为 `deepinfer/<schema>/<scope>/<model-revision>/<layout-id>/<kind>/<shard>/<logical-id>`。同一 scope 可跨用户、会话共享前缀；scope 不是访问控制。用稳定 hash，不用 Python `hash()`，也不把原文放进 key。模型版本、adapter 和其他改变 KV 的输入要区分开。`layout-id` 包含页和窗口版本、dtype/量化、padding、层分组和并行切分；`shard` 按实际分片填写。block 的 `logical-id` 含页位置和完整前缀 hash；SWA 还要带绝对位置、窗口和有效范围，不能只 hash 最后几个 token。
- **一致性**：两池没有原子提交。`exists` 到实际读取之间也可能发生淘汰。只有所需对象全部读完并核对长度、布局与 shard，才按 §1.2 恢复；SWA 缺失不影响已确认的 block 命中。
- **淘汰**：两套 Master 分别设 `eviction_high_watermark_ratio`、`eviction_ratio`、`default_kv_lease_ttl`。查容量看 metrics，不定时批量 `exists`，以免续租。淘汰 SWA 不连带强删共享 block。池满可报缓存写失败或背压，不丢推理请求。
- **容量**：冒烟每池 **1 GiB**。小规模测试先用主 KV **16–64 GiB**、SWA **2–4 GiB**；主 KV 切 NoF 后，这部分算 SSD。按驻留对象数 × 实测对象大小 × 副本数计算，再加碎片和水位余量。block 按去重后的工作集算，SWA 按所有保留的 checkpoint 算（窗口可能重叠）。算上 padding 和附加状态；Master/client 元数据、`local_buffer_size`、staging 和引擎内存另算。用实际请求测命中率和尾延迟，再调容量。

## 6. 工程难点与风险预估

| 优先级 | 容易出错的地方 | 怎么查 |
|---|---|---|
| 1 | CANN 9.3、驱动、编译器和 Mooncake wheel 不兼容，例如 [`bisheng` 编译报错](https://github.com/deepseek-ai/DeepInfer/discussions/308)。 | 逐项测试设备、Mooncake 读写、vendor/SHMEM、DeepInfer 导入。记录镜像 digest、驱动和实际加载的库。 |
| 2 | 不同 rank 恢复长度不一致，或重放覆盖已有 block。 | 对比无缓存的 logits/输出和重放前后的 block。测双命中、单池命中、双 miss、预取位置不符和途中淘汰。 |
| 3 | SWA ring 回卷、padding 或 speculative rollback 造成偏移错误。 | 用官方 state helper 和实际分片大小，逐字节比对；测 `127/128/129`、最后一个 chunk 和 ring 回卷。 |
| 4 | 同进程两个 client 争用端口、ACL context 或 native 全局状态。 | 并发读写，关掉一个 client 检查另一个；分别测 Master、DRAM 存储进程重启、池满和 I/O 超时。同进程实在跑不了再试独立 client 进程加 IPC。 |
| 5 | 跨机后两池争用 NIC，TTFT P99 上升。 | 分开测 host staging 和 RDMA，用实际拓扑测两池并发；不把 RDMA 与 HBM 直传绑在一起。 |

## 7. 分阶段落地

1. 在 A5 单卡检查驱动、Mooncake 读写和 DeepInfer 构建。用合成张量跑通双 DRAM 池及 HBM ↔ host 拷贝。
2. 在 8 卡跑 V4.1-Flash，对照关闭外部缓存时的输出和延迟；再用分段耗时决定容量和传输方式。
3. 主 KV 先测 NoF SSD 经 host buffer 的读写，再切只挂 NoF SSD；SWA 仍走 DRAM。跨机 RDMA、HBM 直传及 NDS 各自单测，不要求同时上线。

具体硬件和通过标准见 [实施计划](./PLAN.md)。MemCache 替换和 KVCM 不在首版。

## 8. 未合入 PR（实现参考）

以下 PR 不在当前固定的 DeepInfer `68f0edb` 中。

- **[#144](https://github.com/deepseek-ai/DeepInfer/pull/144)**：进程内 host 前缀缓存。`deepinfer/hicache/host_cache.py::HostPrefixCache`。两块 pinned host 内存：KV 页（一页一个 128-token block，字节与 GPU block 相同）和 SWA 的 stored region（`select_state_slice_to_store` / `load_state_from_store_to_prefill_cache`）。前缀是 token 哈希链，页 `i` 覆盖 `[0, 128·(i+1))`，两块内存各自 LRU。prefill 结束写入，调用方把 `on_prefill_step` 挂到 `pe_do_save_kvcache`。命中取最长页链，先留出 `DEEPINFER_YOCO_PREFILL_KEEP_TOKENS`，再退到已存 state 的 128 边界；需要 `DEEPINFER_YOCO_PREFILL_TRUNCATION_MODE=compact` 和 `DEEPINFER_PREFILL_STORE_EXTRA_STATE=1`。decode 新产生的 token 不存，下一轮作为 prompt 再存。缓存不出本进程。
- **[#216](https://github.com/deepseek-ai/DeepInfer/pull/216)**：叠在 #144 上，在 host 池下面加一层 Mooncake Store，不替换 host 池。`deepinfer/hicache/mooncake_store.py`。路径是 GPU → 每 rank 的 host 池 → 一个共享 Store。环境变量 `DEEPINFER_HICACHE_MOONCAKE_STORE` 不设则没有这一层。示例配置一个 `master_server_addr`，`global_segment_size` 为 0。页组 key 形如 `dsv4kv/.../g.../`，SWA state key 形如 `state/.../`，进同一个 Store。host 未命中时从 Store 拉回 host 池，再走原来的 host 查找。
- **[#214](https://github.com/deepseek-ai/DeepInfer/pull/214)**：叠在 #197 上，给 PD 分离加 Mooncake Transfer Engine。`deepinfer/hicache/pd_mooncake.py` 的 `GpuArena` / `MooncakeLink`。Prefill 把 KV 页和完整 `TO_CE` state 一次 `transfer_sync_write` 到 decode 的显存区域。默认 `--kv-transport tcp` 不变。这是 P→D 搬运，不是前缀缓存。
- **同一条栈上被这两笔 PR 点名的**：[#147](https://github.com/deepseek-ai/DeepInfer/pull/147) 是离线引擎上的 OpenAI 兼容服务，#144 写明由它构造 `HostPrefixCache`、挂保存 hook，并在入队前调用 `try_resume`。[#195](https://github.com/deepseek-ai/DeepInfer/pull/195) 露出 `Scheduler.add_prompted_sequence` 和 `free_finished_seqs`。[#197](https://github.com/deepseek-ai/DeepInfer/pull/197) 是 `pd_server.py` 的两机 PD 分离；#214 不改它的控制 socket，只换数据面。这三笔的合入状态以各 PR 页为准。

可参考这里的保存 hook、加载和设备内存注册。#144 的 host cache 只供本进程用，#216 的 block 和 SWA 共用一个 Store，两者都把命中退到已存的 SWA checkpoint。本方案分别建池，缺 SWA 时保留已命中的 block，只重放最后 128 token。不接 #214 的 PD 路径。

## 参考与差异

- [DeepInfer `llm_engine.py`](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/deepinfer/engine/llm_engine.py) 的 `LLMEngine::{pe_prepare_save_kvcache,pe_do_save_kvcache,do_save_kvcache}`，[`cache_engine.py`](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/deepinfer/worker/cache_engine.py) 的 `StateBlock` / `GPUCacheInterface::{select_state_slice_to_store,load_state_from_store_to_prefill_cache}`，以及 [官方部署 Q&A](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/doc/inference_deployment_qa.md#swa-kv-cache)。沿用原生布局、checkpoint 和 bounded replay；外部存储换成两个独立的 Mooncake 池。
- [Mooncake Store 部署指南](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/deployment/mooncake-store-deployment-guide.md)、[Python API](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/api-reference/python/mooncake-store.md) 和本仓库的 [KV Store 笔记](../../../../docs/research/mooncake/kv-store.md)。查副本见 [`MasterService::GetReplicaList`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-store/src/master_service.cpp)；DRAM 的 `openSegment` 和 NoF 的 SPDK I/O 见 [`transfer_task.cpp`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-store/src/transfer_task.cpp)。Mooncake 不解析 DeepInfer 的前缀和 checkpoint。
- [Ascend Direct Transport](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/design/transfer-engine/transport/ascend_direct_transport.md) 和仓库的 [Transfer Engine 研究](../../../../docs/research/mooncake/transfer-engine.md)。借鉴注册内存、设备 context 和传输生命周期约束；不从上游 transport 能力推导 A5 上的 Store 直传可用性。
- [Mooncake `transfer_metadata_plugin.h`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/include/transfer_metadata_plugin.h) 的 `MetadataStoragePlugin` 和 [`transfer_metadata.cpp`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/src/transfer_metadata.cpp) 的 `TransferMetadata::sendHandshake` 分离发现与握手；[`nvmeof_transport.cpp`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/src/transport/nvmeof_transport/nvmeof_transport.cpp) 的 `NVMeoFTransport` 使用 NVIDIA `cuFile`，只作 A5 NDS 对照。
- 本仓库的 [vLLM-Ascend 逐层加载笔记](../../../../docs/research/vllm-ascend/layerwise-taxonomy.md) 可参考读入模型 buffer 后再通知计算的顺序。DeepInfer 不复用 vLLM 的 key 或逐层加载逻辑。
