# DeepInfer 引擎侧 KV 适配

状态：首版方案已确认；本 PR 仅交付接口、配置和占位实现，不接入运行时，尚未做 A5 真机验证。

实施顺序、硬件前提和验收标准见 [实施计划](./PLAN.md)。

## 1. 目标与架构

面向昇腾 A5（Ascend 950），基于官方 [`deepseek-ai/DeepInfer`](https://github.com/deepseek-ai/DeepInfer/tree/68f0edbe7f273b2465303b014a5b763b0d3643df)（调研基线 `68f0edb`），首版沿用官方 DeepSeek V4.1-Flash 目标模型与并行配置，不采用内部 fork。官方生产 KV 存储相关代码未完整公开，不能假定可复用 SSD/3FS connector、key 或磁盘格式。首版 block KV（非 SWA 的分页 KV）与 SWA KV（sliding window attention 的窗口状态）分别由两套独立的 Mooncake Store 管理。SWA 池挂内存 segment。主 KV 池可以只挂 NoF SSD segment，不挂内存 segment。不接入 kvcm bridge 或 3FS；PD 分离由另一条适配线负责，本方案不处理。这里是 DeepInfer 专用部署，不改变 lake 主线的分层或 KV 类型约定。

![DeepInfer 双池](deepinfer.svg)

图源：[deepinfer.excalidraw](deepinfer.excalidraw)，在线稿 [excalidraw](https://excalidraw.com/#json=ZURj9Vdm1RfvshzZynm5x,pAtNQITMmMoDh6c4UgapPw)。主图展示目标形态：主 KV 池可只挂 NoF SSD，SWA 池用 DRAM；两类查询发给各自的 Master，payload 直达各自的 Store Service。单机 PoC 先用双 DRAM 和 host staging；图中的 NDS 和 Master 向上接 KVCM 是演进路径，不是首版已实现能力（见 §3、§4）。

DeepInfer 决定存取时机、对象集合与如何重算；存储层只处理不透明字节。每个 Master 管本池的元数据、分配和淘汰，不转发 payload。PoC 默认两个 worker client 均设 `global_segment_size=0`，仅不挂本机 segment，仍可访问池内数据；worker 重启不带走独立 Store Service 的共享副本。每池可独立配置 `global_segment_size >= 0`（字节）：宿主机内存有余、且允许 worker 退出使其本地缓存副本失效时，可用正值向对应 DRAM 池贡献本地 segment。NoF-only 主 KV 模式不挂 block 内存 segment，两池始终隔离。DRAM 不是持久化或故障恢复点。

### 1.1 运行与构建基线

1. 在 A5 上用公开镜像 [`quay.io/ascend/vllm-ascend:v0.34.0rc1-a5`](https://quay.io/repository/ascend/vllm-ascend?tab=tags) 做驱动和 Mooncake 对照冒烟；其 [A5 Dockerfile](https://github.com/vllm-project/vllm-ascend/blob/v0.34.0rc1/Dockerfile.a5) 与已核对的 arm64 镜像元数据显示 CANN 9.3.0、Python 3.12 和 Mooncake NPU `0.3.14.post1`。这是对照环境，不是 DeepInfer 官方镜像。
2. 依据官方 [Build from Source](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/README.md#build-from-source)，在 aarch64 Linux、GCC ≥ 13、CANN 9.3 的干净 Python 3.12 venv 中运行 `DEEPINFER_ACCELERATOR=ascend ./build.sh`。该脚本会安装官方依赖、编译 vendor 算子与 SHMEM，再编译 DeepInfer；保持官方依赖版本，先验证无外部缓存的推理基线。
3. 若 vLLM 镜像中的依赖与 DeepInfer 冲突，改用纯 CANN 9.3 基础镜像自建，再显式安装 [`mooncake-transfer-engine-npu==0.3.14.post1`](https://pypi.org/project/mooncake-transfer-engine-npu/0.3.14.post1/#files)。可从上述 A5 Dockerfile 采用的公开 SWR 构建 `swr.cn-north-12.myhuaweicloud.com/atlas_inference/cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12` 起步；Ascend 官方的 [`quay.io/ascend/cann:9.3.0-beta.1-950-ubuntu22.04-py3.12-devel`](https://quay.io/repository/ascend/cann?tab=tags) 是另一个可取的基础镜像，但它是 beta，不能视为相同构建。镜像存在不代表宿主驱动、CANN/HIXL 动态库和 NPU wheel 的 ABI 已验证。

### 1.2 DeepInfer hook、布局与恢复契约

- **写侧复用 hook**：沿用官方 `LLMEngine::pe_prepare_save_kvcache` / `pe_do_save_kvcache` 和 `do_save_kvcache` 的保存边界；公开 hook 是扩展点，不含内部 KV Store 实现。只从已完成的 device buffer 取数据。block 按引擎分配的原生页存储：每页对应 **128 个逻辑 token**，按实际 layer/shard 的原生字节存，不做统一格式转换。
- **SWA checkpoint**：沿用官方 `StateBlock` 可存区域与 ring 语义。对最后一个 prefill chunk，在完整序列长度 `L` 留出最后一个 token 后按 `C = ((L - 1) // 128) * 128` 对齐；`C < 128` 不保存，中间 chunk 不保存。请求结束时使用引擎最新已完成的 decode state 副本及其对齐锚点，不把当前 ring 尾指针当 checkpoint。保存/加载需沿用官方的有效区域和 ring 重排；128 是对齐/重放单位，不是写入对象的固定字节形状。
- **读侧薄适配**：按请求前缀和官方命中上限生成候选 SWA checkpoint；block 前缀与候选 SWA 的元数据探测及已定位对象的 payload 读取可以并行发起，也可以边加载 block 边检索/预取 SWA，不必等待 block 数据就绪。预取限制在途量并写入尚未发布的 buffer。冻结调度前只提交最长连续且所需 shard 均已就绪的有效 block 前缀，以及与它兼容、已完整校验的 SWA；丢弃不匹配的预取结果。适配层提供数据和命中结果；调度器保留长度、slot、状态和重放决策。

| 读取结果 | 恢复方式 |
|---|---|
| block 前缀与匹配的 SWA checkpoint 都就绪 | 恢复二者，按官方规则处理未命中后缀。 |
| block 命中，SWA miss（含被淘汰） | 采用官方 encoder **bounded replay**：将计算起点回退到命中前缀末尾 128 token 的起点，按官方截断窗口重放该段并接着处理未命中后缀；仅重建重放段的 SWA，不重算或覆盖已命中的 block KV。 |
| 只有 SWA 命中，或没有可用的 block 前缀 | 不单独复用 SWA，按无外部缓存路径正常重算。 |

例如，若按官方上限选出的有效 block 前缀长度为 512，SWA miss 时重放 `[384, 512)`，再处理从 512 开始的未命中后缀；`[0, 512)` 已命中的 block 不被覆盖。bounded replay 截断窗口，是官方近似路径；不能预先承诺与无缓存基线逐位一致。

## 2. 双 Store 配置与隔离

| 配置面 | block Store | SWA Store |
|---|---|---|
| Store 控制面 | 独立 master RPC 地址、管理/metrics 端口 | 另一套 master RPC 地址、管理/metrics 端口 |
| Transfer Engine 发现 | 默认 `P2PHANDSHAKE`，端点间直接交换元数据；也可用目标构建支持的 etcd / Redis / HTTP metadata server 查询 segment、buffer 和 RDMA 握手端点。实际握手仍由传输端点执行 | 集中发现使用每池独立 metadata server 实例，或经实测隔离的命名空间/前缀；验证不会串池。同机端点与监听端口不能冲突 |
| 数据面（见 §4） | PoC 用 DRAM；目标可只向 A 挂 NoF SSD segment，以 host staging 过渡，后续评估 NDS；容量、lease、淘汰和传输配额独立 | 只向 B 注册 DRAM segment；节点内 DMA，跨节点 RDMA（RoCE / IB，或昇腾 HIXL 的 RDMA 路径）；TCP 用于冒烟或缺少 RDMA/HCA 时 |
| 副本与落盘 | 单副本、不启用 Master HA；不把对象另写成文件 | 同左；不借用 A 的空间 |

骨架中的 `DeepInferConfig` 显式配置 `block` 和 `swa`。每个 `MooncakePoolConfig` 有 `master_address`（直连 `host:port`）、`metadata_server`（默认 `P2PHANDSHAKE`；这是发现机制，不是数据传输协议）和 `segment_bytes`（单个 Store Service 挂载的 DRAM 字节数，默认 1 GiB，不是 worker 的 staging buffer 或集群总容量）。启动实现需核验地址确实指向两个不同 Master（骨架只比较字符串），并核验 segment 挂到了预期池。

单机 PoC 每池先挂一个 Store Service，host TCP 只是最简功能基线，不是目标数据面。TE 负责端点发现及实际传输，和 Master 的对象键及副本元数据不是一回事。后续各池可以独立加符合本池介质策略的 segment，worker 的 key 和 API 不变。单副本失效时相关缓存变冷，Master 不可用则绕过该池，回到可安全执行的重算路径。独立 Master/segments 隔离容量和淘汰，不自动隔离主机故障、NUMA、内存带宽、staging buffer 或 NIC；两路分别限制 buffer 和在途请求。

主 KV 的 NoF-only 形态沿用 Mooncake `MasterService::MountNoFSegment` 挂载 `NoFSegment`（自带 `base` 和 `size`）。Put 设 `replica_num=0`、`nof_replica_num=1` 时，`AllocateReplicas` 只从已挂的 NoF segment 分配。这需要构建启用 `USE_NOF`（默认 OFF）。双 DRAM 冒烟后先验证 NoF SSD 经 host staging 的过渡路径，近期目标是主 KV 只挂 SSD、SWA 继续挂内存。PoC 没有证明固定 NPU wheel 可走该 NoF 路径；需验证 host-buffer I/O 和目标构建，不能将现有 CUDA transport 当作 A5 实现。NDS（NPU Direct Storage）是后续直传候选，见 §4。

引擎固定两个槽，block 一个 `StorageBackend`，SWA 一个 `StorageBackend`。近期两个槽都接 Mooncake。以后每个槽可以独立换成 MemCache，四种组合走同一组调用。这是远期，不在近期实现。

## 3. 存储抽象与 kvcm 边界

`StorageBackend` 的最小边界是单对象 `put` / `get_into` / `exists`。初版只接收连续的 host bytes buffer；`get_into` 成功表示目标 buffer 已完整填满，只有确认不存在才返回 `False`，miss/失败后的 buffer 不可消费；超时、传输失败或大小不符则抛错。同步调用返回（包括抛错）后，backend 不得再访问调用方的 buffer；仍在途的 native I/O 必须先 drain，或从一开始就使用 backend 自持的 buffer。`exists` 只是瞬时观测，可能续租，不保证随后读得到。`MooncakeDramStore` 是显式报 `NotImplementedError` 的占位，不连接服务、不返回假 miss。换存储实现只发生在上面两个槽上。主 KV 的 SSD 是 NoF segment，不是把对象从内存副本另写成文件。

骨架在 [`store.py`](store.py)，不注册到 kvcm，也不加载 kvcm 运行时、Mooncake Python 绑定或 NPU SDK。后续接线时，若复用现有 Mooncake 代码，仅复用 [`client.py::StoreClient`](../../backends/mooncake/client.py) 的连接生命周期封装（`connect` / `close`）。block 与 SWA 各自创建独立的 `StoreClient`，分别连接各自的 Master，不共享 client 或连接。该复用不接入 kvcm daemon、Ledger 或 `KvOps` bridge。

[`KvOps`](../../ops/base.py) 仅作接口参考，首版也不复用 vLLM key。其 `exists(Prefix)` 只接收模型名和 token，不能替 DeepInfer 推断 `layout-id`、实际 shard 或 SWA checkpoint；其 `copy/query_task` 的 DRAM 副本 `READY` 也不等于 DeepInfer 的 NPU HBM 已就绪。如后续确有编排需求，再单独定义两者的映射。

引擎/客户端侧参考现有 [AscendStoreConnector](../../../../docs/research/vllm-ascend/layerwise-taxonomy.md) 的存储与计算同步边界，以及 §8 的 DeepInfer PR：#144 的保存 hook 与 host state、#216 的 Store 回填、#214 的 device 注册与传输生命周期。仅借鉴机制，不引入其单 Store、私有 host 池或 PD 路径。按主图，后续由 **Master 主KV** 与 **Master SWA** 向上对接 **KVCM**，由 KVCM 做生命周期、冷热和碎片管理；两套 Master 仍分别掌握池内分配及副本信息，KVCM 不转发 payload，worker 不因此接入 daemon、Ledger 或 `KvOps` bridge。

## 4. A5 NPU HBM ↔ DRAM / NoF SSD

- **传输选型**：节点内 HBM ↔ host buffer 用 DMA；跨节点优先验证 TE 支持的 RDMA（RoCE / IB，或昇腾 HIXL 路径），实际按资源、端点和版本选型。跨机 RDMA 可以先搬 host buffer，不要求直读写 HBM。host TCP 仅作单机最简冒烟或无可用 RDMA/HCA 时的退化路径。
- **写回**：DeepInfer 确认对应 KV 已生成，以计算 stream 的 event/fence 为依赖，从 HBM gather 必需的 pages/shards 到 pinned host staging buffer（D2H）。完成后使用目标构建验证过的 Store bytes API，或注册 host buffer 后使用 `put_from` / `batch_put_from`，写入对应 DRAM segment，或主 KV 的 NoF SSD segment（须先验证 host staging 路径）。Store 成功仅表示单对象可读。
- **读取**：Store 把所需对象传至对应 staging buffer（注册后可用 `get_into` / `batch_get_into`）。核对长度、布局、checkpoint 与 shard 完整性后，H2D/scatter 到 DeepInfer 为本轮分配的 HBM slots。只有选定恢复路径依赖的 shard 与 H2D completion event 齐备后才发布对应的 block table/窗口状态。SWA miss 时不发布残缺窗口，按 §1.2 重放；超时、短读、布局不符等错误单独计数，不改写为 `StorageBackend` miss。引擎只使用已验证的数据；不能建立安全的恢复状态时回到无外部缓存路径。
- **生命周期**：staging 按 NUMA 放置，先做有界、可复用的 buffer pool；区分 NPU 可 DMA 的 pinned host buffer 与 Transfer Engine 可注册的 buffer，A5 上分别验证。计算、D2H/H2D 和 native I/O 全部完成或确认已 drain 后才能回收相应 buffer、注销内存或销毁 client；超时只结束等待、不释放仍在途的内存。停机先停提交，再 drain，再注销/关闭。
- **后续直传候选**：若分段实测表明 staging 拷贝显著拖高 TTFT P99，再评估 A5 Store DRAM ↔ NPU HBM 直传，验证 CANN/HIXL、Mooncake wheel、ACL context、内存注册/注销、HBM 对齐及跨机校验。主 KV 用 NoF SSD 时，单独评估 **NDS（NPU Direct Storage）** 在 NoF SSD ↔ NPU HBM 之间搬运字节，跳过应用层 host staging。它对标 NVIDIA GDS；Mooncake 的 CUDA `nvmeof_transport` + `cuFile` 只是实现参考，不证明 Mooncake 已支持 A5 NDS。须在实机确认 CANN/驱动、Mooncake 构建、NoF 目标及对齐/I/O 完成语义，验证读写一致性、故障重算和收益。首版不依赖直传、不启用 A3 专用 FabricMem。

## 5. Key、淘汰与容量

- **Key 契约**：`deepinfer/<schema>/<scope>/<model-revision>/<layout-id>/<kind>/<shard>/<logical-id>` 是逻辑结构，线上编码由引擎侧统一生成。首版允许同一共享 scope 内不同用户/会话共享相同前缀；user/session ID 不参与 key，但 scope 不能替代部署的访问隔离。用稳定编码/hash，不使用 Python 随机化 `hash()`，也不把原始 prompt 放入 key。`layout-id` 隔离不兼容布局，覆盖原生页/窗口布局版本、dtype/量化、padding、层分组与并行切分；`shard` 描述实际数据分片，不假定每 rank 必然独有一份。block 的 `logical-id` 绑定页位置和该位置完整前缀身份（如 chained prefix hash）；SWA checkpoint 还绑定绝对锚点、窗口和有效范围，不能仅按最后 W 个 token 寻址。模型修订、adapter 或额外影响 KV 的输入也必须隔离，不能仅按模型展示名复用。
- **完整性**：两池没有跨池 commit；单对象写成功不等于 checkpoint 可恢复。按同一前缀与恢复锚点校验对象，预期 shard/长度/layout 不完整时，不拼接不匹配的 SWA 和 block。单靠 `exists`、group ID 或一次 batch 不能发布原子快照；对象可能在探测和读取之间被淘汰。完整 SWA 状态不可用不取消已校验的 block 命中；是否重放按 §1.2 的引擎规则判定。
- **淘汰**：两个 master 分别配置 `eviction_high_watermark_ratio`、`eviction_ratio`、`default_kv_lease_ttl`，以目标版本文档及实测为准。读/exists 可能续租；监控不做周期性批量 exists 来摸容量，优先使用 metrics 或已验证的无副作用管理 API。初期不依赖 pin、跨池联动淘汰或长期保活；一侧淘汰可能使另一侧对象暂时无法配对，但共享 block 不应随某条 SWA 状态一起强删。满池时返回缓存写失败或背压信号，不在这里丢推理请求。
- **容量初估**：双 DRAM 冒烟每池 **1 GiB**；小规模实测暂按 block 池 **16–64 GiB**、SWA 池 **2–4 GiB**，是单副本起始预算，不是最终额度。转为 NoF-only 后 block 额度计入 SSD，不计入主机 DRAM。各池介质预算至少覆盖 `∑(驻留对象数 × 实测对象字节数 × 副本数) + allocator 碎片和水位余量`；block 按去重后的工作集和真实 rank/layer 字节统计，SWA 按 checkpoint 数与实测窗口字节统计，重叠窗口可能重复存储。算上 padding、附加状态；Master/client 元数据、`local_buffer_size`、pinned staging 和引擎内存另算。根据实际 trace 的完整命中、仅 block 命中/重放、双 miss 和分段 P99/ITL 调整容量，不把 lake 主线 [SLO](../../../../docs/features/slo.md) 当成本适配已达标。

## 6. 工程难点与风险预估

| 顺序 | 难点与影响 | 规避与验证 |
|---|---|---|
| 1 · 最高，开工阻断 | **A5 + CANN 9.3 + DeepInfer 源码编译与 ABI 对齐**。镜像标签一致不代表宿主驱动、`bisheng`/libstdc++、Torch/torch-npu、SHMEM、HIXL 和 Mooncake wheel 一起可用。社区已有 [`bisheng` 构建失败案例](https://github.com/deepseek-ai/DeepInfer/discussions/308)。 | 先验证容器设备和 Mooncake 写读，再按官方干净 venv 分别验证 vendor/SHMEM、DeepInfer import 和无缓存推理；记录镜像 digest、驱动与实际加载的库版本。依赖冲突走 §1.1 的纯 CANN 基础镜像路径。 |
| 2 · 高，正确性 | **读侧编排与 bounded replay**。读回完成前推进调度、跨 rank 命中不一致，或回退计算位置时覆盖已命中 block，会让结果偏离引擎语义。 | 只在排程冻结前交接逐 shard 校验结果，等 completion event 后再发布。比对无缓存基线的 logits/输出与重放前后的 block；覆盖双命中、仅 block 命中、仅 SWA 命中、双 miss、预取锚点不匹配与途中淘汰。 |
| 3 · 高，正确性 | **原生页与 SWA ring 偏移**。128 是逻辑页长，不是每个 shard 的物理尺寸；window 回卷、padding、speculative rollback 或锚点错一位都可能读到等长但错误的数据。 | 从引擎实际分配和官方 state helper 取布局/偏移并用 `layout-id` 隔离；做字节级 round-trip，覆盖 `127/128/129`、最后 chunk、ring 回卷和不同实际 shard，不把公开 Q&A 的示例字节数硬编码。 |
| 4 · 中高，可用性 | **同进程双 Mooncake client 隔离与故障降级**。监听地址、ACL context、native 全局状态与内存注册可能冲突；超时不代表 I/O 已退出。 | 实测并发 setup/read/write、关闭一个 client 后另一个继续工作，以及独立 Master/Store Service 重启、池满和超时 drain；保留错误指标和无缓存重算路径。若目标 wheel 无法安全同进程共存，再评估每池独立 client 进程和 IPC，仍不合并池。 |
| 5 · 后续，性能 | **多机池化的网络演进**。TCP 单机结果不能外推到跨机；共享 NIC、NUMA、拓扑与注册限制会影响 TTFT P99。 | 用单机 TCP 做可复现基线；扩到多机时按 A5 实际网络验证 RDMA（RoCE / IB、HIXL）及分段吞吐、尾延迟和两池争用。不把更换网络和 HBM 直传绑在一起。 |

## 7. 分阶段落地

本 PR 只收敛设计与离线骨架。后续按以下顺序实施：

1. **验证镜像与构建**：A5 单卡验证驱动、对照镜像的 Mooncake 写读、DeepInfer 源码编译与 import；完整 V4.1-Flash 无外部缓存基线留到 8 卡精度环节。
2. **跑通单机双池 host staging**：两套独立 Master + Store Service，每池 1 GiB DRAM、单副本、worker 默认不挂 segment；用 host TCP 做最简基线，验证 HBM ↔ staging DMA、并行探测/回填及单池失效重算。
3. **做精度与性能实测**：核对 logits/输出与重放不改写 block；测 DMA、Store I/O、重放与 TTFT P50/P99/ITL。多机时验证目标 RDMA（RoCE / IB / HIXL）和独立加 segment。主 KV 验证 NoF SSD ↔ host staging ↔ NPU 后可切 NoF-only，SWA 仍用 DRAM。
4. **按数据决定演进**：分别评估 DRAM ↔ NPU HBM 直传和主 KV NoF SSD ↔ NPU 的 NDS；先证明 A5/CANN/驱动/Mooncake 兼容和读写正确，再比较收益。后续按需实现两套 Master 向上接 KVCM；MemCache 替换、3FS 和客户端 kvcm bridge 不进入首版。

### 只待 A5 真机验证

- **版本组合**：对照镜像、源码构建和 NPU wheel 在实际 A5 驱动上是否可复现；记录最终可用的 CANN/HIXL/驱动版本及镜像 digest。
- **恢复与精度**：原生页和 ring 映射、跨 shard 同步、命中组合及故障降级是否正确；以无缓存基线和官方 bounded replay 行为确认 logits/输出的验收容差，验证已命中 block 不被覆写。
- **资源与收益**：同进程双 client 是否能独立运行和收尾，两池真实对象大小、容量与水位/lease 如何校准，分段耗时是否表明直传或多机高速网络有收益。
- **主 KV SSD**：验证目标构建的 `NOF_SSD` 和 host staging 能否正确读写；若评估 NDS，再确认 A5、CANN、驱动与 Mooncake 能否跳过应用层 staging，并对比 TTFT P99。

## 8. 未合入 PR（实现参考）

这些改动不在本仓库 submodule 的 `68f0edb` 里。2026-12-04 查阅时 [#144](https://github.com/deepseek-ai/DeepInfer/pull/144)、[#214](https://github.com/deepseek-ai/DeepInfer/pull/214)、[#216](https://github.com/deepseek-ai/DeepInfer/pull/216) 都是 open。文件路径是各 PR 分支上的，不是已发布树。

- **[#144](https://github.com/deepseek-ai/DeepInfer/pull/144)**：进程内 host 前缀缓存。`deepinfer/hicache/host_cache.py::HostPrefixCache`。两块 pinned host 内存：KV 页（一页一个 128-token block，字节与 GPU block 相同）和 SWA 的 stored region（`select_state_slice_to_store` / `load_state_from_store_to_prefill_cache`）。前缀是 token 哈希链，页 `i` 覆盖 `[0, 128·(i+1))`，两块内存各自 LRU。prefill 结束写入，调用方把 `on_prefill_step` 挂到 `pe_do_save_kvcache`。命中取最长页链，先留出 `DEEPINFER_YOCO_PREFILL_KEEP_TOKENS`，再退到已存 state 的 128 边界；需要 `DEEPINFER_YOCO_PREFILL_TRUNCATION_MODE=compact` 和 `DEEPINFER_PREFILL_STORE_EXTRA_STATE=1`。decode 新产生的 token 不存，下一轮作为 prompt 再存。缓存不出本进程。
- **[#216](https://github.com/deepseek-ai/DeepInfer/pull/216)**：叠在 #144 上，在 host 池下面加一层 Mooncake Store，不替换 host 池。`deepinfer/hicache/mooncake_store.py`。路径是 GPU → 每 rank 的 host 池 → 一个共享 Store。环境变量 `DEEPINFER_HICACHE_MOONCAKE_STORE` 不设则没有这一层。示例配置一个 `master_server_addr`，`global_segment_size` 为 0。页组 key 形如 `dsv4kv/.../g.../`，SWA state key 形如 `state/.../`，进同一个 Store。host 未命中时从 Store 拉回 host 池，再走原来的 host 查找。
- **[#214](https://github.com/deepseek-ai/DeepInfer/pull/214)**：叠在 #197 上，给 PD 分离加 Mooncake Transfer Engine。`deepinfer/hicache/pd_mooncake.py` 的 `GpuArena` / `MooncakeLink`。Prefill 把 KV 页和完整 `TO_CE` state 一次 `transfer_sync_write` 到 decode 的显存区域。默认 `--kv-transport tcp` 不变。这是 P→D 搬运，不是前缀缓存。
- **同一条栈上被这两笔 PR 点名的**：[#147](https://github.com/deepseek-ai/DeepInfer/pull/147) 是离线引擎上的 OpenAI 兼容服务，#144 写明由它构造 `HostPrefixCache`、挂保存 hook，并在入队前调用 `try_resume`。[#195](https://github.com/deepseek-ai/DeepInfer/pull/195) 露出 `Scheduler.add_prompted_sequence` 和 `free_finished_seqs`。[#197](https://github.com/deepseek-ai/DeepInfer/pull/197) 是 `pd_server.py` 的两机 PD 分离；#214 不改它的控制 socket，只换数据面。这三笔的合入状态以各 PR 页为准。

和本方案的差别：block KV 与 SWA 没有各用一个 master。#144 的两块 host 内存各自 LRU，但是进程私有。#216 只有一个 Store。恢复点退到已经存了 state 的边界，不是 block 命中保留、只重放最后 128。

## 参考与差异

- [DeepInfer `llm_engine.py`](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/deepinfer/engine/llm_engine.py) 的 `LLMEngine::{pe_prepare_save_kvcache,pe_do_save_kvcache,do_save_kvcache}`，[`cache_engine.py`](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/deepinfer/worker/cache_engine.py) 的 `StateBlock` / `GPUCacheInterface::{select_state_slice_to_store,load_state_from_store_to_prefill_cache}`，以及 [官方部署 Q&A](https://github.com/deepseek-ai/DeepInfer/blob/68f0edbe7f273b2465303b014a5b763b0d3643df/doc/inference_deployment_qa.md#swa-kv-cache)。沿用原生布局、checkpoint 和 bounded replay；外部存储换成两个独立的 Mooncake 池。
- [Mooncake Store 设计](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/design/store/mooncake-store.md)、[部署指南](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/deployment/mooncake-store-deployment-guide.md)、[Python API](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/api-reference/python/mooncake-store.md) 和仓库的 [KV Store 研究](../../../../docs/research/mooncake/kv-store.md)。源码锚点：`mooncake-store/include/types.h::ObjectKey`，`mooncake-store/include/master_service.h::MasterService::{MountSegment,PutStart,PutEnd,GetReplicaList}`。借鉴 opaque key、单对象写发布和元数据/数据面分离；前缀/SWA 语义及跨池恢复判定不交给 Store。
- [Ascend Direct Transport](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/design/transfer-engine/transport/ascend_direct_transport.md) 和仓库的 [Transfer Engine 研究](../../../../docs/research/mooncake/transfer-engine.md)。借鉴注册内存、设备 context 和传输生命周期约束；不从上游 transport 能力推导 A5 上的 Store 直传可用性。
- [Mooncake `transfer_metadata_plugin.h`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/include/transfer_metadata_plugin.h) 的 `MetadataStoragePlugin` 和 [`transfer_metadata.cpp`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/src/transfer_metadata.cpp) 的 `TransferMetadata::sendHandshake` 分离发现与握手；[`nvmeof_transport.cpp`](https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-transfer-engine/src/transport/nvmeof_transport/nvmeof_transport.cpp) 的 `NVMeoFTransport` 使用 NVIDIA `cuFile`，只作 A5 NDS 对照。
- 本仓库 [`backend.py::MooncakeBackend._verify_missing`](../../backends/mooncake/backend.py)、[`client.py::StoreClient.connect`](../../backends/mooncake/client.py)、[`keys.py::KeyComputer.keys_for_tokens`](../vllm/keys.py)。借鉴「引擎计算 key、client 按版本封装、控制面以实际副本判 READY」的分工；不继承绑定 vLLM key、单池和 kvcm 编排的实现。
