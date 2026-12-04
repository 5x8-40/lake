# deepinfer-a KV cache 存储后端设计

状态：提案；本 PR 仅交付接口、配置和占位实现，不接入运行时。

## 1. 目标与架构

面向昇腾 A5。deepinfer 原有存储路径基于 SSD，其 3FS 相关实现不公开，不能假定可复用其 connector、key 或磁盘格式。首阶段用 DRAM：block KV（非 SWA 层的分块 KV）与 SWA KV（sliding window attention 层的窗口状态）分别由两套独立的 Mooncake Store 管理。这里是 deepinfer 的专用部署，不改变 lake 主线的分层或 KV 类型约定。

```text
deepinfer KV manager / connector   ←→   可选的 kvcm 控制面 bridge
  ├─ 解析 block / SWA、布局、shard 和 checkpoint
  ├─ 调度 NPU HBM ↔ host buffer 数据拷贝
  └─ 按 KV 类型选择 StorageBackend
       ├─ block → Mooncake Store A：master A + block DRAM segments
       └─ SWA   → Mooncake Store B：master B + SWA DRAM segments
```

deepinfer 决定何时存取、需要哪些对象以及何时可恢复推理；适配层只处理不透明字节。每个 master 管本池的元数据、分配和淘汰，不转发 payload；数据在 worker client 与持有 DRAM segment 的 client 之间经 Transfer Engine 搬运。可验证的部署起点是让独立 store service 挂载 DRAM，worker 以不挂载 segment 的 client 身份访问（`global_segment_size=0`）；这样 worker 退出不会带走该 service 所持有的副本。进程可同机或分机，最终拓扑待定。DRAM 不是持久化或故障恢复点。

## 2. 双 Store 配置与隔离

| 配置面 | block Store | SWA Store |
|---|---|---|
| Store 控制面 | 独立 master RPC 地址、管理/metrics 端口 | 另一套 master RPC 地址、管理/metrics 端口 |
| Transfer Engine 发现 | 初测可用 `P2PHANDSHAKE`；若使用集中 metadata service，使用本池独立实例或已验证的隔离命名空间 | 同规则；同机部署不得复用冲突的 transport endpoint/监听端口 |
| 数据面 | 一组只向 A 注册的 DRAM segments；独立容量、lease、淘汰策略和传输配额 | 一组只向 B 注册的 DRAM segments；分别配置、计量和告警 |
| 副本与落盘 | DRAM 副本；关闭 master offload 和 client SSD offload，不配置 SSD/DFS 副本 | 同左；不借用 A 的空间，配置副本数不等于已验证的副本数 |

骨架中的 `DeepInferConfig` 显式配置 `block` 和 `swa`。每个 `MooncakePoolConfig` 有 `master_address`（初期为可路由的直连 `host:port`）、`metadata_server` 和 `segment_bytes`（单个持有 DRAM 的 client 初始挂载量，不是 worker staging buffer 或集群总容量）。启动实现还需核验两个地址确实指向不同 master（骨架只拒绝相同字符串）以及 segment 确实挂到预期池。若启用 HA，同一发现服务上的两池要使用不同 `cluster_id`；进程级 `MC_STORE_CLUSTER_ID` 不能假定能为同进程双 client 各设一值。端口、设备 context、native 全局状态先做双 client 并行验证；若目标 build 无法安全共存，再比较每池独立 client 进程的 IPC 成本。

独立 master/segments 隔离容量和淘汰，不自动隔离主机故障、NUMA、内存带宽、staging buffer 或 NIC。初测分别限制两路 buffer 和在途请求，观察单池压测是否抬高另一路尾延迟；再决定是否要独立主机或 NIC。

## 3. 存储抽象与 kvcm 对接

`StorageBackend` 的最小边界是单对象 `put` / `get_into` / `exists`。初版只接收连续的 host bytes buffer；`get_into` 成功表示目标 buffer 已完整填满，只有确认不存在才返回 `False`，失败后的 buffer 不可消费；超时、传输失败或大小不符则抛错。`exists` 只是瞬时观测，可能续租，不保证随后读得到。`MooncakeDramStore` 是显式报 `NotImplementedError` 的占位，不连接服务、不返回假 miss。未来 SSD 或 3FS 实现可以沿用对象 I/O 语义，再按验证过的能力扩展 batch、异步提交、durability 或 range I/O，不预设 Mooncake offload 就是 deepinfer 的 3FS 路径。

`deepinfer-a/` 是仓库目录名，Python 模块名是 `deepinfer_a`。当前没有安装或 `kvcm` 注册逻辑；可将 `deepinfer-a/` 放进 `PYTHONPATH` 做离线验证。存储抽象不依赖 `kvcm`、Mooncake Python 绑定或 NPU SDK。

| [`KvOps`](../../ops/base.py) 边界 | 后续 bridge 的对接条件 |
|---|---|
| `exists(Prefix)` | 由 deepinfer 提供可解析的模型版本、布局及 checkpoint 上下文，再把 `Prefix` 展开为所需的 block/SWA 对象和 shard。`Prefix(model_id, token_ids)` 本身不带这些信息；不足时拒绝调用，不猜 key。所有必需对象都存在才为真；连接错误、短回或非法返回码映射为 `QueryError`，不是 miss。 |
| `copy` / `query_task` / `abandon` | 只有有明确的目标实例 DRAM segment、任务 API 和目标副本核验时才接：聚合两个池的任务号并保留池归属，全部所需副本落到正确 rank 的目标 segment 才是 `READY`。此处不是 NPU HBM 已可消费；`abandon` 是放弃跟踪，不是取消传输。 |
| `capability` / 其他操作 | 按部署版本和实际接线声明能力，不把上游支持等同于 adapter 可用。在最小合同 `capability/copy/query_task/abandon/exists` 完成前不在 kvcm 注册；不承诺 `move`、keepalive、`pin`、`remove`、`promote/demote` 或 `retain`。 |

bridge 若需要同步 native RPC，使用有界 executor；调用方超时不等于 native 调用已经停止。第一阶段由 deepinfer 直连 StorageBackend，不依赖 kvcm daemon、Ledger 或 vLLM key。

## 4. A5 NPU HBM ↔ DRAM

- **写回**：deepinfer 确认对应 KV 已生成，以计算 stream 的 event/fence 为依赖，从 HBM gather 必需的 pages/shards 到 pinned host staging buffer（D2H）。D2H 完成后，使用经目标 build 验证的 Store bytes API，或注册 host buffer 后使用 `put_from` / `batch_put_from`，经 Transfer Engine 写入对应 DRAM segment。对每个对象确认提交结果；Store 成功仅表示单对象可读。
- **读取**：按同一 checkpoint 计算两个池各自需要的对象；Store 把对象传至对应 staging buffer（注册后可用 `get_into` / `batch_get_into`）。核对对象长度、布局与 shard 完整性后 H2D/scatter 到 deepinfer 为本轮分配的 HBM slots。只有所有必需 shard 和 H2D completion event 都就绪，才发布 block table/窗口状态给计算 stream。部分命中或读失败不发布不完整状态；按 deepinfer 支持的方式重算所需上下文，全量重算是正确性基线。
- **生命周期**：staging 按 NUMA 放置，先做有界、可复用的 buffer pool；区分 NPU 可 DMA 的 pinned host buffer 与 Transfer Engine 可注册的 buffer，A5 上分别验证。计算、D2H/H2D 和 native I/O 全部完成或确认已 drain 后才能回收相应 buffer、注销内存或销毁 client；超时只结束等待、不释放仍在途的内存。停机先停提交，再 drain，再注销/关闭。
- **后续直传候选**：Ascend Direct Transport 文档支持 H2D/D2H，但不证明指定 A5、CANN/HIXL、Mooncake wheel 与 allocator 的组合支持从 Store 直接读写现有 HBM arena。验证 ACL context、基址对齐、注册与注销、端点和跨机数据校验后，再基于 P99、带宽和资源竞争决定是否去掉应用层 staging。本阶段不开启文档标注为 A3-only 的 fabric memory 模式，也不承诺零拷贝。

## 5. Key、淘汰与容量

- **Key 候选**：`deepinfer-a/<schema>/<scope>/<model-revision>/<layout-id>/<kind>/<shard>/<logical-id>`。由 deepinfer 侧提供稳定、无歧义的编码或 hash；不用 Python 进程随机化 hash，也不直接包含原始 prompt。`layout-id` 覆盖 dtype/量化、block 大小、层分组与并行切分；`shard` 描述实际数据分片而非简单假定每 rank 独有一份。block 的 `logical-id` 绑定 block 位置和完整前缀身份（例如 chained prefix hash），SWA 的 `logical-id` 绑定同一恢复点的前缀身份、绝对位置与窗口语义（每层窗口、必要 page 范围和有效长度）；不能仅用最后 W 个 token 作 key。对带 adapter、非文本输入或特定 position 编码的模型，应由引擎定义影响 KV 复用的额外身份字段。未确认 deepinfer 格式前不固化 hash 算法、block 大小或 SWA snapshot 粒度。
- **完整性**：两池没有跨池 commit。设恢复点所需对象集合由引擎确定；任何必需对象丢失、长度/版本不符或不同恢复点的状态不可拼接，则该恢复点不可用。首选评估 immutable key 和消费时全量校验，不把 `exists`、group ID 或一次批量 API 当成原子发布。若需 manifest 或 epoch，须另定生成、校验、回收以及并发覆盖语义；即使有 manifest，读取时仍可能遭遇淘汰。
- **淘汰**：两个 master 分别配置 `eviction_high_watermark_ratio`、`eviction_ratio`、`default_kv_lease_ttl`，以目标版本文档及实测为准。读/exists 可能续租；监控不做周期性批量 exists 来摸容量，优先使用 metrics 或已验证的无副作用管理 API。初期不依赖 pin、跨池联动淘汰或长期保活；一侧淘汰可能使另一侧对象暂时无法配对，但共享 block 不应随某条 SWA 状态一起强删。满池时返回缓存写失败或背压信号，不在这里丢推理请求。
- **容量**：分池计算 `物理 DRAM 预算 ≥ ∑(同时驻留对象数 × 实际对象字节数 × 目标副本数) + allocator 碎片和水位余量`。block 按工作集去重后的 block 数和真实 rank/layer 字节统计；SWA 按可保留的 checkpoint 数和每个 checkpoint 的实际窗口页字节数统计，独立 snapshot 可能重复存储重叠窗口。字节数包含 padding 与附加状态，不能直接用全模型理论值除以 TP。另算每 host 的 master/client 元数据、`local_buffer_size`、pinned staging 与应用内存，避免把它们算进可用 segment。先用真实 trace 求不同容量下的**联合可恢复命中率**，再定两池比例；同时观察 per-pool hit/evict/write failure、分配失败时的空闲与碎片、双池部分命中、回源重算和 D2H/传输/H2D 分段 P50/P99 对 TTFT、ITL 的影响。不把 lake 主线的 [SLO](../../../../docs/features/slo.md) 数值当成本适配已达标。

## 6. 风险与待决策

| 待决策 | 决策所需证据 |
|---|---|
| deepinfer 用哪个版本和 hook？block/SWA 恢复单位、rank/layout 和兼容 key 是什么？ | 拿到引擎调用边界、对象样本与已知正确的 SWA 恢复样例；重点验证窗口回卷、边界/部分页、跨 rank 和位置编码。 |
| 哪些对象定义一次可恢复 checkpoint？缺一侧能否只重算 SWA？ | 对照不使用缓存的输出；先验证全量重算，再比较可选的局部重算和 manifest/epoch，未验证时不混用两池结果。 |
| 如何部署双池？选哪个 Mooncake/CANN/HIXL build、是否需要多副本或 master HA？ | A5 双 client/双 service 同机与跨机验证、端点/进程级配置隔离以及 worker、store、master 分别掉线的结果。 |
| 两池的水位/TTL/DRAM 预算与性能目标是什么？是否投入直传？ | 采集 workload 的联合命中、容量/碎片、写放大、重算和 A5 P99，比较 staging 与直传。 |
| 何时引入 kvcm bridge，以及 SSD 或 3FS 优先验证哪一个？ | 明确外部编排需求、存储可用接口和预期故障/持久语义；保持独立主路径。 |

## 7. 分阶段落地

1. **骨架（本 PR）**：冻结边界以便评审，离线验证可 import、双池配置隔离及占位操作明确失败，不接运行时。
2. **CPU PoC**：两套 master + DRAM segments，针对确认的 Mooncake build 验证单对象读写、缺失和错误区分、双池错配、单池满载/下线及局部成功不报完整命中。确定部署拓扑后才实装 client 生命周期。
3. **A5 正确性**：接 deepinfer hook 与 staging，分别做 block / SWA 金丝雀测试，再跑双池联合恢复和跨机 TP。验收缓存恢复与不读缓存的推理结果一致（按模型约定容差），覆盖回卷、布局不匹配、单池 miss/掉线及超时后 buffer drain。
4. **性能与演进**：用真实 trace 测联合命中与 TTFT/ITL、调整分池容量；用相同 workload 对比直传。按确认需求分别接 kvcm bridge、SSD 或 3FS，不把它们设为 DRAM PoC 的前置条件。

## 参考与差异

- [Mooncake Store 设计](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/design/store/mooncake-store.md)、[部署指南](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/deployment/mooncake-store-deployment-guide.md)、[Python API](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/api-reference/python/mooncake-store.md) 和仓库的 [KV Store 研究](../../../../docs/research/mooncake/kv-store.md)。源码锚点：`mooncake-store/include/types.h::ObjectKey`，`mooncake-store/include/master_service.h::MasterService::{MountSegment,PutStart,PutEnd,GetReplicaList}`。借鉴 opaque key、单对象写发布和元数据/数据面分离；前缀/SWA 语义及跨池恢复判定不交给 Store。
- [Ascend Direct Transport](https://github.com/kvcache-ai/Mooncake/blob/main/docs/source/design/transfer-engine/transport/ascend_direct_transport.md) 和仓库的 [Transfer Engine 研究](../../../../docs/research/mooncake/transfer-engine.md)。借鉴注册内存、设备 context 和传输生命周期约束；不从上游 transport 能力推导 A5 上的 Store 直传可用性。
- 本仓库 [`backend.py::MooncakeBackend._verify_missing`](../mooncake/backend.py)、[`client.py::StoreClient.connect`](../mooncake/client.py)、[`keys.py::KeyComputer.keys_for_tokens`](../../engines/vllm/keys.py)。借鉴「引擎计算 key、client 按版本封装、控制面以实际副本判 READY」的分工；不继承绑定 vLLM key、单池和 kvcm 编排的实现。
