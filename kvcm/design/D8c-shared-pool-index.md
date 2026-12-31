# D8c：共享池管理面 C++ 统一索引与实例负载表设计

> **代码位置**：`kvcm/cpp/index/`（C++20 实现，含独立库目标 `kvcm_index_core` / `kvcm_index_server` 与 `kvcm_cluster_load`）。
> **总架构对应**：对应 [`kvcm-arch.svg`](kvcm-arch.svg) 中的两个独立边界——**`kv-token 索引 Conductor`**（三层块位置、会话亲和与落池热度）与 **`集群管理（引擎与存储状态感知）`** 中的 **实例负载表（`InstanceLoadTable`）**。
> **适配基线**：Mooncake `v0.3.13.post1`（零修改 Mooncake 源码）、vLLM `0.30.0` / `vllm-ascend 0.30.0`（支持原生 ZMQ KV Events 与 32 字节链式 SHA-256 哈希值）、系统原生 `libzmq >= 4.3.4`（兼容 Ubuntu `libzmq3-dev 4.3.5` 与 openEuler/HCE 3.0 `zeromq-devel 4.3.4`）。

---

## 1. 这套组件解决什么问题

大模型推理服务里，同一段历史前缀的 KV 块可能同时分散在三个层级：
1. **L0 显存（HBM）**：正在执行推理的节点本地显存里，命中后几乎零搬迁、直接复用；
2. **L1 共享内存池（DRAM）**：本机 DRAM（走本机 H2D 搬迁）或集群内其他节点的 Mooncake 共享 DRAM 池（走跨机 RDMA 拉取）；
3. **L2 二级共享介质（3FS / NoF / Mooncake 冷层）**：已降层到共享磁盘或网络存储里，拉取带宽低于内存池、高于重新计算。

如果 Router 只看共享内存池、看不见各节点 HBM 现状和实时排队拥塞，就容易把请求送去「DRAM 里有、但 HBM 没命中且排队很长」的节点，或者在多条相同前缀请求并发到达时把它们全砸向同一台节点导致踩踏。

按 [`kvcm-arch.svg`](kvcm-arch.svg) 的模块边界，本文涵盖两个物理隔离、独立部署/链接的 C++20 模块：

1. **`kv-token 索引 Conductor`（`kvcm_index_server` / `kvcm_index_core`）**：作为单实例纯内存索引服务运行在 `kvcm 管理面`，一次查询向 Router 与调度器返回四类块与会话事实：
   - **三层前缀命中长度**：每个候选节点在 L0 HBM 已确认命中多少 token（`hbm_prefix_tokens`）、刚派发在途预计会命中的 token（`speculative_hbm_prefix_tokens`）、L1 本地 DRAM 命中多少 token（`local_dram_prefix_tokens`）、L1 共享池全局可拼齐多少 token（`pool_prefix_tokens`），以及综合 L0 + L1 + L2 无需重算的总前缀长度（`fillable_prefix_tokens`）。
   - **按来源切分的缺段补拉清单（`fetch_segments`）**：跳过候选节点本地 HBM 已确认命中的块，将其余块按连续相同来源合并为半开区间 `[start, end)`，逐段写明精确来源（`local_dram`、`remote_dram`、`3fs`、`nof`、`local_disk`、`secondary_media`、`missing`、`unknown`），清晰区分本机 H2D、跨机 RDMA 与二级介质读取成本。
   - **前缀落池热度与当前副本数（`prefix_hotness`）**：当请求显式开启 `include_hotness = true` 时，返回该前缀在共享 DRAM 池中的访问热度（最高分、平均分、最热块下标）以及最热块目前在 DRAM 池里的存活副本数（`hottest_block_pool_replicas`），辅助控制面识别单副本热点并触发跨节点热复制。
   - **会话亲和与块引用事实（`session`、`ref_counts`）**：当请求携带 `session_id` 时，随路返回上次执行节点、是否在线、前缀长度以及 D8 七态生命周期信息（`state`、`eta_ms`、`reuse_prob`）；控制面需要核查某个块是否正被活跃会话使用时，通过 `POST /blocks/ref_counts` 直接获取实时引用计数。
2. **集群管理实例负载表（`kvcm_cluster_load` / `kvcm::cluster::InstanceLoadTable`）**：归属 `集群管理（引擎与存储状态感知）`，不链接进 `kvcm_index_server`，独立保存全集群引擎的排队 token、请求队列数、预估排队时延、HBM 与 DRAM 池占用率、网卡出口利用率与在途拉取字节数（1,000 台实例常驻 `< 64 KiB`、无锁写时复制、超过 5 秒未更新自动标 `stale`）。Router 选路采用两步组合：先查 `kv-token 索引 Conductor` 拿到三层命中与会话亲和，再查独立 `InstanceLoadTable` 获取负载与拥塞信号完成预测 TTFT 选路。

---

## 2. 系统职责边界与双路隔离护栏

| 层 | 持有状态 | 职责 | 边界 |
|---|---|---|---|
| **`kv-token 索引 Conductor`（`kvcm_index_core` / `kvcm_index_server`）** | 实例目录 + 模型规格映射 + L0 `HbmTable` + L1/L2 `ChunkTable` + ZMQ 订阅器 + 热度草图 + 会话表与块引用计数表 | 维护全集群三层 KV 位置视图、在途推测占位、落池前缀热度与会话亲和；一次 HTTP 查询吐出选路与补拉所需的全部 KV 事实 | 纯内存单实例、每次启动生成随机 `service_boot_id`；只记录完整逻辑块状态，不存 TP/DP 分片数、物理 URI 或 segment；不承载节点排队/网卡负载表；不做物理搬迁编排、保活租约与最终删池裁决 |
| **集群管理实例负载表（`kvcm_cluster_load`）** | 独立实例编号目录 + 无锁写时复制负载槽位数组（`< 64 KiB`） | 接收引擎与存储节点心跳，维护排队 token、排队时延、HBM/DRAM 占用与网卡出口拥塞；超 5 秒自动降级为 `stale` | 与 `kvcm_index_server` 零符号依赖、零链接耦合；只存实例级瞬时负载，不接触块哈希与前缀索引 |
| **`kvcm 控制面`（`kvcm/kvcm/`）** | 实例拓扑、任务台账、保活租约 | 接收选路与治理意图，按各实例 TP 展开物理分片并调度 Mooncake copy / promote / remove；上报共享池就绪与对账状态 | 专注执行态，不持有全局前缀与 HBM 索引 |
| **推理引擎（vLLM / SGLang）** | 本地 HBM 显存与请求排队队列 | 通过 ZMQ PUB 推送 HBM 块增删与清空事件；定期向集群管理上报节点排队与网卡负载 | 零修改引擎推理主路径，沿用原生 ZMQ 协议 |
| **Mooncake Master** | 物理分片副本、segment、lease | 持有物理分片真值；全池最后一份副本移除时通知池侧下线；提供零副作用 Admin 抽查接口 | 零修改 Mooncake 源码 |

五条核心架构护栏：
1. **L0 HBM 与 L1/L2 共享池严格双路隔离**：引擎 ZMQ 事件、`/hbm/events`、`/hbm/snapshot`、`/hbm/speculative` 只允许修改 `HbmTable`；Mooncake 与二级介质接口（`/batch_mark_ready`、`/batch_remove_pool`、`/batch_apply_pool_status`、`/batch_invalidate_instance`）只允许修改 `ChunkTable`。两条通道彻底解耦，HBM 清空（`AllBlocksCleared`）绝不会误伤 DRAM 共享池记录，共享池淘汰也绝不会误删节点显存里的活块。
2. **实例双单调编号（`inst_id` 与 `hbm_slot_id` 独立递增）**：实例目录为每台在线实例分别维护 DRAM 编号 `inst_id` 和 HBM 编号 `hbm_slot_id`。当某台引擎触发 `AllBlocksCleared`、快照重建或 ZMQ `publisher_id` 变化时，只推进该实例的 `hbm_slot_id`，瞬间在 O(1) 时间内把该实例在 `HbmTable` 里的全部旧显存块屏蔽失效，同时保持 `inst_id` 不变，DRAM 共享池里的本机块不受任何影响。
3. **纯内存单实例运行，零磁盘状态文件**：服务每次启动使用 OpenSSL 密码学随机数生成 32 位十六进制 `service_boot_id` 并在 `/healthz`、`/stats`、`/instances/register` 与 `/query*` 响应中返回。若索引服务自身重启，上游检测到 `service_boot_id` 变化即可重新注册实例与同步快照，零磁盘状态文件运维面。
4. **网络短时抖动可原号重连，仅对被新进程顶替的旧号短期拉黑**：主动注销（`POST /instances/unregister`）只将实例移出在线集合，不拉黑其运行代次 `incarnation`，网络闪断后同一进程可用原 `incarnation` 立即重连。只有当新启动的同名进程携带新 `incarnation` 顶替在线旧进程时，才将旧进程的 `(instance_name, old_incarnation)` 记入 300 秒短期黑名单，防止旧进程重启前在途发出的迟到写请求污染新进程状态。
5. **按逻辑块建索引，异构 TP 共用同一模型规格**：所有块表均以整段 `block_size` 个 token 的 32 字节链式 SHA-256 哈希值为键。Prefill（如 TP=2/4）与 Decode（如 TP=8）只要 `model_spec` 一致，共用同一张 `HbmTable` 与 `ChunkTable` 直接复用前缀。

---

## 3. 整体架构与内部组件说明

### 3.1 `kv-token 索引 Conductor`（对应 `kvcm-arch.svg` 管理面索引）

![KVCM C++ 共享池管理面统一索引架构图](kvcm-shared-pool-index-arch.svg)

`kvcm_index_server` 内部按职责拆为 **2 个轻量目录 + 4 组核心状态组件 + 1 个原生 ZMQ 后台订阅器**，各表物理隔离、按分桶独立加锁，并由后台清理线程周期回收下线编号、溢出回缩、过期行、热度半衰、过期会话与过期黑名单：

#### 3.1.1 实例目录（`InstanceDirectory`）

推理进程故障后常以同名原地重启，重启后原显存和本地内存状态全部清零。实例目录以 `(instance_name, incarnation)` 识别运行代次，为每次有效注册分配永不复用的 4 字节单调递增 DRAM 编号 `inst_id` 与 HBM 编号 `hbm_slot_id`（`0` 表示空槽）。

- **无锁写时复制快照**：注册、注销、推进 `hbm_slot_id` 属于低频变更，写锁内复制新只读 `Snapshot` 后原子发布，读路径通过线程本地缓存校验 `epoch` 即可无锁判活（编号跨度不超过 `1,048,576` 时自动物化为 O(1) 滑窗位图，超大跨度回退哈希集合）。
- **O(1) 隔离重启、清空与闪断重连语义**：同名换代重启同时更换 `inst_id` 与 `hbm_slot_id`；引擎 HBM 清空或快照重建只调用 `advance_hbm_epoch` 更换 `hbm_slot_id`；被顶替的旧代次进入默认 300 秒短期黑名单，超时由后台清理线程移除。网络闪断触发注销后，同一进程以原 `incarnation` 重连不会被黑名单拦截，目录仍为其分配新的单调 `inst_id` 与 `hbm_slot_id`（旧编号对应的历史缓存视图自动失效，需重新上报就绪或同步 HBM 快照）。

#### 3.1.2 模型规格映射（`IndexEngine::models_`）

`model_spec` 是逻辑模型命名空间键（如 `"qwen3-v1-b128-bf16"`），保存 `model_id`、`kv_dtype`、`block_size`、`hash_seed` 等注册属性，并各自指向一对独立的 `HbmTable` 与 `ChunkTable`。重复注册相同配置幂等返回，属性冲突返回 HTTP `400`。

#### 3.1.3 L0 显存块表（`HbmTable`，单行 32 字节）

每个 `model_spec` 独享一张 256 分桶平铺哈希表，专门记录逻辑块在各推理节点 HBM 中的**确认态**与**在途推测态**。编译期强制断言 `sizeof(HbmRow) == 32` 且 `sizeof(std::pair<Digest32, HbmRow>) == 64`（键值对正好占满 1 条 64 字节 CPU 缓存行）：

| 区域 | 字节偏移 | 宽度 | 字段 | 作用 |
|---|---:|---:|---|---|
| **Key（32 B）** | `0..31` | `32 B` | `Digest32` | 逻辑块 32 字节链式 SHA-256 哈希值（前 8 B 桶内直算、次 8 B 分桶路由） |
| **Value（32 B `HbmRow`）** | `0..15` | `16 B` | `inline_slots[4]`（`uint32_t[4]`） | 最多内联 4 个确认持有该块 HBM 副本的 `hbm_slot_id`，零堆分配 |
| | `16..23` | `8 B` | `overflow`（`unique_ptr<vector<uint32_t>>`） | 确认副本超 4 台时堆上按升序存放；副本回落至 `<= 4` 时搬回内联并立即释放堆内存 |
| | `24..27` | `4 B` | `spec_slot_id`（`uint32_t`） | 最近一次在途派发记录的目标节点 `hbm_slot_id`（防并发踩踏） |
| | `28..29` | `2 B` | `spec_deadline_mod`（`uint16_t`） | 推测态到期单调秒（对 65536 取模，默认 2 秒 TTL，环绕安全比较） |
| | `30` | `1 B` | `meta`（`uint8_t`） | 低 4 bit 存内联有效槽数 `0..4`，高 4 bit 存行版本号 `0..15` |
| | `31` | `1 B` | `referenced`（`ClockRef`） | 1 字节原子访问标记位，供分桶 Clock 淘汰零竞争使用 |

每个分桶单独维护 `overflow_rows` 与 `speculative_rows` 计数，`HbmTable::stats()` 按分桶 O(1) 聚合，无需扫描哈希表。

#### 3.1.4 L1/L2 共享池块表（`ChunkTable`，单行 32 字节）

每个 `model_spec` 独享一张 256 分桶平铺哈希表，记录逻辑块在 L1 本地 DRAM、L1 共享池与 L2 二级共享介质中的可用状态。编译期同样断言 `sizeof(ChunkRow) == 32` 且键值对共 64 字节：

- **`PoolState`（`uint8_t`）**：`0 = kUnknown`（未知）、`1 = kAbsent`（确认共享 DRAM 池无副本）、`2 = kPresent`（确认共享 DRAM 池有副本）。
- **`MediaMask`（`uint8_t` 位掩码，`0..7`）**：`1 << 0 = kMediaDisk`（3FS 共享磁盘）、`1 << 1 = kMediaLocalDisk`（Mooncake 冷层提示）、`1 << 2 = kMediaNof`（NoF 网络存储），支持按位或叠加。
- **二级介质存活保护**：`POST /batch_remove_pool` 默认 `clear_media = 0`（仅清除 DRAM 副本并标记 `pool_state = absent`，不误伤 3FS/NoF 位图）；当某行仍携带存活的二级介质位（`media != 0`）时，即使 DRAM 负缓存 `ttl_sec` 到期，读路径与后台 GC 仅将 DRAM 状态退回 `kUnknown` 并清零 `deadline_sec`，保留存活的 3FS/NoF 记录。
- **内存布局**：`inline_ids[4]`（16 B，最多内联 4 个本机 DRAM `inst_id`）+ `overflow`（8 B，超 4 副本自动溢出并支持回缩）+ `deadline_sec`（4 B 单调秒级 TTL，保护负缓存行）+ `revision`（1 B）+ `state_len`（1 B）+ `media`（1 B）+ `referenced`（1 B 原子 Clock 位）。

#### 3.1.5 原生 ZMQ 订阅器（`ZmqKvEventSubscriber`，`libzmq >= 4.3.4`）

服务内置单后台轮询线程，通过标准 `<zmq.h>` C API（兼容 `libzmq >= 4.3.4`，不依赖 `4.3.5` 独有符号，无需 `cppzmq`）订阅 vLLM / SGLang 引擎的 ZMQ PUB 端口：
- **协议解析**：复用 `nlohmann::json::from_msgpack` 解析标准 3 帧消息 `[topic, seq_big_endian_u64, msgpack_payload]`，同时兼容 vLLM tagged-array 与 tagged-map 两种 `EventBatch` 编码格式，自动过滤非 GPU 介质事件（仅接纳 `GPU` / `HBM` 或未声明介质字段的事件）。
- **双键桥接 LRU（32 字节 SHA-256 与 64 位整数哈希值双路接入）**：引擎直接下发 32 字节 `bin` SHA-256 块哈希值时直接写入 `HbmTable`；若上游引擎下发 64 位整型 `block_hash`，订阅器以该 `model_spec` 的 `VllmChainHasher::seed_digest(hash_seed)` 作为首块（`parent_block_hash == null`）父哈希值，结合 `token_ids` 与每订阅点独立的双键有界 LRU 实时还原出与 `/query` 及 `ChunkTable` 逐字节一致的 32 字节链式 SHA-256 哈希值，并在收到 `BlockRemoved` 时按 64 位键反查精准清除。
- **重启优先于序号跳变判断**：先检测 `publisher_id` 变更（触发 `advance_hbm_epoch` O(1) 清 HBM、递增 `publisher_restarts` 并重置该订阅点期望 `seq`），再在同代次内统计 `seq_gaps`，避免引擎重启产生误报跳变。
- **动态热管理与生命周期安全**：`start()`、`stop()` 与 `add_subscription()` 统一由生命周期互斥锁串行保护，支持启动参数 `--zmq-sub` 静态配置及运行时 `/hbm/subscriptions/{add,remove}` 零重启增删订阅。

#### 3.1.6 前缀热度草图（`HotnessSketch`，固定 `8 MiB`）

独立于 `ChunkTable` 的固定内存 4 行 × 4 位饱和计数器（`0..15`）Count-Min Sketch：
- **落池访问计数口径**：仅对位于共享 DRAM 池（`pool_state == present`）且并非所有在线候选节点都已在 HBM 命中的块执行无锁原子 CAS 自增（上限 15），过滤掉被 HBM 完全吸收的访问，使热度聚焦真正落池的跨机/H2D 读取。
- **零内存膨胀与周期半衰**：无论块表扩展到 100 万块还是 1,000 万块，草图恒定占用 `8 MiB`（可通过 `--hotness-bytes` 调整）；后台清理线程每隔 `hotness_halflife_sec`（默认 300 秒）对全表字节执行一次右移减半（`>> 1`）。
- **直接服务热复制决策**：查询传入 `include_hotness = true` 时，在 `prefix_hotness` 中输出 `max_score`、`avg_score`、`hottest_block_idx` 以及最热块当前在 DRAM 池里的存活副本数 `hottest_block_pool_replicas`。

#### 3.1.7 会话状态表（`SessionTable`）与块引用计数表（`BlockRefTable`）

- **`SessionTable`（64 分桶，纯单键 `session_id`）**：保存会话所属 `model_spec`、最近执行实例（`last_instance_name` + `last_inst_id`）、保序去重后的 `prefix_hashes`、TTL、以及 D8 七态生命周期字段（`state ∈ [0..6]`、`eta_ms`、`reuse_prob`）。支持 `merge_prefix = false`（覆盖/压缩精确 diff）与 `merge_prefix = true`（并行分叉增量并集）双语义。
- **`BlockRefTable`（64 分桶，纯事实实时计数）**：仅保存 `ref_count >= 1` 的活跃引用块，引用归零即删除条目，由控制面按需调用 `POST /blocks/ref_counts` 实时读取精确引用计数。

---

### 3.2 集群管理实例负载表（`kvcm_cluster_load`，对应 `kvcm-arch.svg` 集群管理）

![KVCM 集群管理实例负载表架构图](kvcm-instance-load-arch.svg)

`kvcm_cluster_load` 位于 `kvcm/cpp/index/cluster_load/`（命名空间 `kvcm::cluster`），作为独立静态库目标编译，不链接进 `kvcm_index_server`，严格对应 [`kvcm-arch.svg`](kvcm-arch.svg) 的 **集群管理（引擎与存储状态感知）** 模块：

- **独立实例目录与紧凑槽位（`< 64 KiB`）**：内部维护 `(instance_name, incarnation) -> slot_id` 映射；单实例槽位 `CompactLoadSlot` 编译期断言 `<= 64 B`（打包 `waiting_prefill_tokens`、`running_prefill_tokens`、`running_requests`、`waiting_requests`、`estimated_queue_ms`、`hbm_kv_usage_ratio`、`num_gpu_blocks`、`dram_pool_usage_ratio`、`nic_egress_util`、`inflight_pull_bytes` 与 `updated_at_ms`），1,000 台实例常驻内存低于 `64 KiB`。
- **无锁写时复制快照与 5 秒 `stale` 降级**：批量写入（`upsert_batch`）在写锁内复制不可变 `Snapshot` 后以 `std::shared_ptr` 原子发布；Router 与弹性扩缩并发读取（`get` / `get_batch`）全程无锁，超过 `stale_ttl_ms`（默认 5,000 ms）未收到心跳自动置 `stale = true`，收到新心跳立即恢复鲜活。实例注销后调用 `prune_dead()` 回收离线槽位。
- **Router 两步组合调用**：Router 收到请求后，第一步调用 `kv-token 索引 Conductor`（`IndexEngine::query_by_hash` / `POST /query*`）获取候选节点的 L0/L1/L2 前缀命中、`fetch_segments`、会话亲和与前缀热度；第二步批量读取独立 `InstanceLoadTable` 获取各候选节点排队时延、显存水位、网卡出口利用率与 `stale` 标记，联合计算预测 TTFT 并过滤拥塞或过期节点（集成测试见 `tests/test_router_composition.cpp`）。

---

## 4. 查询契约与三层计算语义

`POST /query` 与 `POST /query_by_hash` 在一次请求内完成三层位置查表、缺段归类、落池热度评估与可选会话快照汇总：

1. **三层命中口径（逐候选实例计算）**：
   - `hbm_prefix_tokens`：从块 0 起，该候选实例在 `HbmTable` 中**已确认连续命中**的 token 数。
   - `speculative_hbm_prefix_tokens`：从块 0 起，该候选实例在 `HbmTable` 中**已确认或 2 秒在途推测连续命中**的 token 数（恒满足 `>= hbm_prefix_tokens`）。
   - `local_dram_prefix_tokens`：从块 0 起，该候选实例在 `ChunkTable` 本机 DRAM 中连续命中的 token 数。
   - `pool_prefix_tokens`（请求级全局值）：从块 0 起，L1 共享 DRAM 池中连续可用的 token 数。
   - `fillable_prefix_tokens`：从块 0 起，综合 L0 确认 HBM + L1 本机/共享 DRAM + L2 二级介质（3FS / NoF / Mooncake 冷层）连续无需重算的总 token 数。
2. **缺段补拉清单（`fetch_segments`）**：
   - 当 `include_fetch_segments = true`（兼容入参别名 `include_ranges`，默认 `true`）时生成；仅跳过已在该候选节点本地 HBM 确认命中的块，其余块按连续相同 `(source, media)` 合并为半开区间 `[start, end)`，来源优先级如下：
     1. 本机 DRAM 有副本 → `local_dram`（本机 H2D 搬迁）；
     2. 共享 DRAM 池有副本 → `remote_dram`（跨机 RDMA 拉取）；
     3. 仅二级介质有副本 → 按位标为 `3fs`（仅 `kMediaDisk`）、`nof`（仅 `kMediaNof`）、`local_disk`（仅 `kMediaLocalDisk`）或混合 `secondary_media`；
     4. 确认共享池与二级介质均无副本 → `missing`；
     5. 未收录 → `unknown`。
3. **响应不变量**：
   - `0 <= hbm_prefix_tokens <= speculative_hbm_prefix_tokens <= num_full_blocks * block_size`
   - `0 <= hbm_prefix_tokens <= fillable_prefix_tokens <= num_full_blocks * block_size`
   - `0 <= local_dram_prefix_tokens <= pool_prefix_tokens <= fillable_prefix_tokens <= num_full_blocks * block_size`

---

## 5. `kvcm_index_server` HTTP/1.1 JSON 接口全览（与 `src/http_server.cpp` 逐项对齐）

所有接口均基于 `cpp-httplib` 与 `nlohmann/json`，启用 `TCP_NODELAY`、Keep-Alive、16 MiB 请求体上限与 4096 队列上限。参数或格式错误返回 HTTP `400`，目标会话不存在或未定义路径返回 HTTP `404`。实例负载上报与查询由独立模块 `kvcm_cluster_load` 承载，不在 `kvcm_index_server` 暴露。

| 分类 | 端点 | 入参字段与默认值 | 响应字段 |
|---|---|---|---|
| **三层联合查询** | `POST /query`、`POST /query_by_hash` | `model_spec`（必填）、`token_ids[]` 或 `seq_hashes[]`（必填）、`candidates[{instance_name, incarnation?}]`、`decision_id?`、`session_id?`、`include_fetch_segments?`（别名 `include_ranges`，默认 `true`）、`include_hotness?`（默认 `false`）、`record_hotness?`（默认 `true`）、`block_size?`、`hash_seed?` | `decision_id, model_spec, service_boot_id, directory_epoch, block_size, pool_prefix_tokens, candidates[{instance_name, incarnation, status, hbm_prefix_tokens, speculative_hbm_prefix_tokens, local_dram_prefix_tokens, fillable_prefix_tokens, fetch_segments[{start, end, source, media}]}], session?, prefix_hotness?`（`prefix_hotness` 仅在 `include_hotness=true` 时返回） |
| **L0 HBM 事件** | `POST /hbm/events` | `model_spec`、`instance_name`、`incarnation?`、`stored?[]`（64-hex）、`removed?[]`（64-hex）、`all_cleared?`（默认 `false`） | `hbm_slot_id, stored_applied, removed_applied, skipped_dead, epoch_advanced, directory_epoch` |
| **L0 HBM 快照** | `POST /hbm/snapshot` | `model_spec`、`instance_name`、`incarnation?`、`digests?[]`（64-hex） | `hbm_slot_id, stored_applied, skipped_dead, epoch_advanced, directory_epoch`（自动推进 `hbm_slot_id` O(1) 替换旧显存视图） |
| **L0 在途推测** | `POST /hbm/speculative` | `model_spec`、`instance_name`、`incarnation?`、`digests[]`、`ttl_sec?`（默认 `2`，范围 `1..300`）、`cancel?`（默认 `false`） | `applied, skipped_dead` |
| **ZMQ 订阅管理** | `POST /hbm/subscriptions/add`、`POST /hbm/subscriptions/remove`、`GET /hbm/subscriptions` | 新增：`endpoint, model_spec, instance_name, topic_prefix?, block_size?, hash_seed?, dual_key_capacity?`（默认 `262144`）；移除：`endpoint` | 新增：`subscribed, zmq_enabled`；移除：`removed`；查询：`zmq_enabled, subscriptions[{endpoint, model_spec, instance_name, topic_prefix, connected, last_seq, has_seq, publisher_id, msgs_received, batches_applied, blocks_stored, blocks_removed, all_cleared, publisher_restarts, seq_gaps, ignored_non_gpu, unresolved_int_hashes, decode_errors, dual_key_size}]` |
| **L1/L2 池写入与对账** | `POST /batch_mark_ready`、`POST /batch_apply_pool_status`、`POST /batch_invalidate_instance`、`POST /batch_remove_pool` | `batch_mark_ready`：`model_spec, instance_name/inst_id, incarnation?, digests[], media?(0..7), ttl_sec?`；`batch_remove_pool`：`model_spec, digests[], ttl_sec?(默认 0), clear_media?(默认 0，不误清存活 L2 位)` | `batch_mark_ready`：`applied, skipped_dead, inst_id, directory_epoch`；`batch_apply_pool_status`：`applied`；`batch_invalidate_instance`：`updated, not_found`；`batch_remove_pool`：`removed, not_found` |
| **会话与块引用** | `POST /sessions/upsert`、`POST /sessions/get`、`POST /sessions/delete`、`POST /blocks/ref_counts` | `upsert`：`session_id, model_spec?, last_instance_name?, last_inst_id?, state?, eta_ms?, reuse_prob?, ttl_sec?, merge_prefix?(默认 false), prefix_hashes?`；`ref_counts`：`model_spec, digests[]` | `upsert`：`session_id, stored, created, expired_immediately, last_inst_id, last_instance_live, expires_at_sec, updated_at_sec, prefix_len, directory_epoch`；`delete`：`session_id, deleted`；`ref_counts`：`model_spec, ref_counts[]` |
| **目录与规格管理** | `POST /instances/register`、`POST /instances/unregister`、`POST /models/register` | `register`：`instance_name, incarnation`；`unregister`：`instance_name, incarnation?`；`models/register`：`model_spec, model_id?, kv_dtype?, block_size?, hash_seed?, num_shards?, max_chunks?, max_hbm_chunks?` | `register`：`service_boot_id, instance_name, incarnation, inst_id, hbm_slot_id, replaced_inst_id, directory_epoch, reused_existing`；`unregister`：`unregistered, inst_id, hbm_slot_id, directory_epoch` |
| **健康与统计** | `GET /healthz`、`GET /stats` | — | `/healthz`：`status, service_boot_id, zmq_enabled`；`/stats`：`service_boot_id`, 池表汇总与 `per_model[]`, HBM 表汇总（含 `hbm_gc_shrunk_overflows`）与 `per_model_hbm[]`, 实例目录与黑名单计数, 会话与引用块计数, `hotness_sketch_bytes`, `hotness_decays`, ZMQ 汇总（`zmq_enabled, zmq_subscriptions, zmq_msgs_received, zmq_blocks_stored, zmq_blocks_removed, zmq_all_cleared, zmq_seq_gaps, zmq_publisher_restarts, zmq_decode_errors`）, `rss_bytes, vm_size_bytes` |

---

## 6. 仿真收益场景逐项对照验收表 + 实测成本账单

### 6.1 仿真收益场景逐项对照验收表（对照 `kvcm/sim/` 明确能力边界）

| 编号 | 仿真核心收益场景 | 所需管理面与集群管理能力 | C++ 模块落地实现与能力边界 | 验证状态 |
|---|---|---|---|---|
| **S1** | **三层位置感知的预测 TTFT 路由** | 一次查询区分 L0 HBM、L1 本机 DRAM（H2D）、L1 远端 DRAM（RDMA）与 L2 二级介质，避免只看池命中选错高搬迁代价节点 | `HbmTable`（32 B）+ `ChunkTable`（32 B）联合评估，单次 `/query*` 返回 `hbm_prefix_tokens`、`local_dram_prefix_tokens`、`pool_prefix_tokens`、`fillable_prefix_tokens` 与区分 `local_dram` / `remote_dram` 的 `fetch_segments`。<br>**当前边界**：暂不逐块返回远端 DRAM 的具体源持有节点列表（`kvcm/sim/kvcm_sim/locality.py` 中用于逐源节点出口争用精确估算），当前按候选节点自身出口利用率与缺段来源层级估算。 | 已通过单测 + x86/鲲鹏实机压测 |
| **S2** | **高并发同前缀请求防踩踏** | Router 派发尚未完成 Prefill 时，后续并发请求需感知在途占位，避免全部拥堵到同一节点 | `HbmRow` 内置单槽 2 秒在途推测位与 `POST /hbm/speculative`，查询返回 `speculative_hbm_prefix_tokens`，ZMQ 确认写入后自动转正，2 秒超时失效且不污染确认态。 | 已通过单测 + TSan 并发压测 |
| **S3** | **缺段按来源精细补拉与代价估算** | 告知执行侧本地 HBM 缺失块应走本机 H2D、跨机 RDMA、3FS 还是 NoF 拉取，避免三处隐身或误估成本 | `include_fetch_segments=true` 仅跳过已确认 HBM 块，按连续相同来源输出 `local_dram` / `remote_dram` / `3fs` / `nof` / `local_disk` / `secondary_media` / `missing` / `unknown`；`batch_remove_pool` 默认 `clear_media=0` 且 GC 保护存活 L2 位图。 | 已通过单测 + HTTP 压测 |
| **S4** | **排队拥塞与网卡出口热避让** | 命中再高如果节点排队过长或网卡打满，TTFT 仍会劣化；选路需同步读取实时负载 | 独立集群管理模块 `kvcm_cluster_load`（`InstanceLoadTable`，`< 64 KiB`、无锁写时复制、5 秒 `stale` 自动降级），Router 组合调用 `kv-token 索引 Conductor` 与 `InstanceLoadTable` 完成联合评分。<br>**当前边界**：与 S1 一致，当前提供各候选节点自身负载，尚未与远端 DRAM 块级源节点做联合出口争用聚合。 | 已通过 `kvcm_instance_load_tests` + `kvcm_router_composition_tests`（含 ASan/TSan） |
| **S5** | **热点前缀识别与跨节点热复制** | 识别频繁落池访问且全池副本数偏少的热前缀，驱动控制面主动多副本复制分散网卡读热点 | 固定 8 MiB `HotnessSketch`（4×4 位饱和计数 + 300 秒周期右移半衰），仅对位于共享 DRAM 池且未被所有在线候选节点在 HBM 吸收的块计数，开启 `include_hotness=true` 时返回 `prefix_hotness`（最高/平均分 + 最热块当前 DRAM 副本数）。<br>**与仿真差异**：`kvcm/sim/kvcm_sim/hotspot.py` 采用逐页精确浮点 EWMA，本索引采用固定内存 4 位近似饱和计数以换取千万块级恒定 8 MiB 内存与零写锁开销。 | 已通过单测（含 GC 300s 半衰验证）+ 压测 |
| **S6** | **原生对接 vLLM / SGLang HBM 实时事件流** | 无需外部消息中间件即可低延迟同步引擎 HBM 块增删与清空，并兼容 32 字节 SHA-256 与 64 位整数哈希值 | 内置 `ZmqKvEventSubscriber`（标准 `<zmq.h>` C API，兼容 `libzmq >= 4.3.4`，复用 `nlohmann::json::from_msgpack` + 以 `seed_digest(hash_seed)` 起链的双键 LRU + `publisher_id` 重启优先于 `seq_gaps` 判定）。 | 已通过真实 `ZMQ_PUB -> SUB` 端到端测试（含 64 位整型直连 `/query` 命中）与解码压测 |
| **S7** | **多轮 Agent 会话亲和、上下文压缩与无队列引用核查** | 追踪会话最近执行节点、D8 七态信号与活跃前缀引用，防止压缩或并发分叉误删共享块 | 单键 `SessionTable`（`merge_prefix` 覆盖/并集双语义、在线亲和校验、TTL 过期回收）+ `BlockRefTable` 实时计数（`POST /blocks/ref_counts`），无异步事件队列与消费积压风险。 | 已通过单测（含过期回收释放引用验证）+ TSan 零竞争压测 |
| **S8** | **实例重启隔离、HBM 清空隔离与网络短抖动自愈** | HBM 清空不误伤 DRAM 池；节点闪断注销后可原号重连；旧进程迟到写绝不污染新进程；服务重启可被上游立即可察 | 双单调编号（`inst_id` / `hbm_slot_id`）+ 仅顶替旧号进 300 秒黑名单 + 随机 `service_boot_id` + 纯内存零磁盘状态文件。 | 已通过 x86/鲲鹏 40 万+ 次 Churn 压测（0 违规、4,096 溢出 100% 回缩） |

### 6.2 实测成本账单（x86_64 与昇腾 Kunpeng 920 双平台实机）

`kvcm_index_server` 装载 **100 万条 `ChunkTable` + 10 万条 `HbmTable` + 10 万条 `SessionTable`（20 万活跃引用块）+ 8 MiB `HotnessSketch` + ZMQ 订阅器**，独立集群管理模块 `kvcm_cluster_load` 承载 **1,000 台实例 `< 64 KiB` 负载表**，Release C++20 `-Wall -Wextra -Wpedantic -Werror` 构建零告警，32 块（4,096 token）/请求、8 候选实例、`Errs = 0`。

- **x86_64 环境**：4 vCPU Intel Xeon，`g++ 13.3.0`，Ubuntu `libzmq3-dev 4.3.5`（Release `ZMQ=ON/OFF`、ASan+UBSan、TSan 全量 3 套 14 组 CTest 测试通过）。
- **Kunpeng 920 实机环境**：192 核 / 8 NUMA `aarch64`，HCE 3.0，`g++ 12.3.1`，OpenSSL `3.0.12`，`zeromq-devel 4.3.4`（核心引擎压测基线实测于 commit `120b577`）。

#### 内存成本账单

| 组件 | 所属边界 | 测试规模 | x86_64 实测 | Kunpeng 920 实机实测 | 放缩至 1,000 万池块 + 100 万 HBM + 10 万会话预估 |
|---|---|---|---:|---:|---:|
| `ChunkTable`（L1/L2，256 分桶） | `kvcm_index_server` | 1,000,032 块 | `81.84 MiB`（`85.82 B/块`） | `81.96 MiB`（`85.94 B/块`） | `~820 MiB` |
| `HbmTable`（L0 显存，256 分桶） | `kvcm_index_server` | 100,032 块 | `7.23 MiB`（`75.79 B/块`） | `7.18 MiB`（`75.30 B/块`） | `~72 MiB` |
| `HotnessSketch`（4×4 位） | `kvcm_index_server` | 全集群固定 | `8.00 MiB` | `8.00 MiB` | `8 MiB`（恒定） |
| `SessionTable + BlockRefTable`（64 分桶） | `kvcm_index_server` | 100,000 会话 / 200,002 引用块 | `40.43 MiB`（`423.98 B/会话`） | `50.24 MiB` | `~45–50 MiB` |
| **`kvcm_index_server` 常驻内存合计（RSS）** | **`kv-token 索引 Conductor`** | **100 万池 + 10 万 HBM + 10 万会话** | **`~137.5 MiB`** | **`~156 MiB`** | **`~970 MiB`（< 1 GiB）** |
| `InstanceLoadTable`（独立库） | `集群管理`（`kvcm_cluster_load`） | 1,000 实例 | `< 0.06 MiB`（`< 64 KiB`） | `< 0.06 MiB` | `< 0.1 MiB` |

#### 延迟与吞吐成本账单（32 块 = 4,096 token，8 候选实例，`Errs = 0`）

| 测试项 | x86_64（4 vCPU） | Kunpeng 920（192 核 `aarch64` 实机） |
|---|---|---|
| 进程内 `query_by_hash`（三层 + 热度） | 1c `160.1k QPS`（P99 `0.006 ms`）；4c `196.8k QPS`（P99 `0.027 ms`） | 16c `397.8k QPS`（P99 `0.065 ms`） |
| 进程内 `query_by_hash`（三层 + `fetch_segments`） | 1c `150.8k QPS`（P99 `0.010 ms`）；4c `192.3k QPS`（P99 `0.028 ms`） | 32c `406.6k QPS`（P99 `0.124 ms`） |
| 进程内 `query_tokens`（含 SHA-256，4,096 tok） | 4c `61.7k QPS`（P99 `0.072 ms`） | 32c `298.8k QPS`（P99 `0.128 ms`） |
| HTTP `/query_by_hash`（三层 + 热度） | 4c `26,441 QPS`（P99 `0.166 ms`）；8c `27,064 QPS`（P99 `0.453 ms`） | 32c `110,935 QPS`（P50 `0.286` / P99 `0.345 ms`） |
| HTTP `/query_by_hash`（三层 + `fetch_segments`） | 4c `24,746 QPS`（P99 `0.295 ms`）；8c `25,774 QPS`（P99 `0.558 ms`） | 32c `107,187 QPS`（P99 `0.353 ms`） |
| HTTP `/hbm/events`（32 块/批） | 4c `57,172 req/s`（`183 万块/秒`，P99 `0.113 ms`） | 32c `224,699 req/s`（`719 万块/秒`，P99 `0.183 ms`） |
| ZMQ 单线程解码 + `HbmTable` 入表（16 块/批） | `130,880 批/秒`（`209.4 万块/秒`，`7.64 µs/批`） | `79,378 批/秒`（`127.0 万块/秒`，`12.60 µs/批`） |
| 动态重启 + 扩缩 + 后台清理（`--mode churn`） | `413,208` 查询、`45,528` 拦截、`0` 违规、`4,096` 溢出 100% 回缩 | `425,781` 查询、`45,600` 拦截、`0` 违规、`4,096` 溢出 100% 回缩 |

---

## 7. 协议兼容与开源实现对照

### 7.1 协议兼容基线

- **vLLM 0.30.0 链式 SHA-256 哈希值**：`VllmChainHasher` 严格复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`BINUNICODE` 阈值规则、`MEMOIZE`），结合 OpenSSL 3.0+ `EVP_MD_fetch` 硬件加速（x86_64 SHA-NI / aarch64 ARMv8 Crypto），与 `vllm 0.30.0` / `vllm-ascend 0.30.0` 逐字节一致。
- **vLLM / SGLang ZMQ KV Events**：原生对接标准 3 帧 `[topic, seq_be64, msgpack]` 协议，兼容数组/字典双编码格式与 32 字节 SHA-256 / 64 位整数双键模式。
- **Mooncake `v0.3.13.post1`**：零源码修改，完整兼容 Admin `GET /batch_query_keys` 低频抽样对账与二级介质标记。

### 7.2 开源参考对照与 `HbmTable` / `ChunkTable` 分表理由

| 参考项目 | 源码符号 / 文档位置 | 借鉴内容 | 本服务的取舍与演进 |
|---|---|---|---|
| **阿里 Tair KVCM** | `kv_cache_manager/meta/meta_local_backend.h::MetaLocalBackend`、`meta_indexer.h::MetaIndexer` | 256 分桶平铺哈希、小集合内联 + 大集合溢出自动回缩、无反向索引、靠读门控与后台渐进清理 | 去掉物理 URI 与 `LocationSpec`（从 320–400 B/行压缩到 32 B/行），并在同进程内并列拆出同等紧凑的 L0 `HbmTable` |
| **llm-d Router (EPP)** | `pkg/kvcache/kvblock/index.go`、推测索引（TTL 2 s）与 ZMQ 事件管线（见 `docs/research/llm-d/`） | 2 秒在途推测态防并发踩踏、`seq` 跳变观测与基于 ZMQ PUB/SUB 的事件订阅管线 | 将在途推测位直接折叠进 32 B `HbmRow` 零额外分表开销，同时结合共享 DRAM 池与 L2 二级介质形成统一三层返回 |
| **NVIDIA Dynamo Router** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`、`registry.rs::IndexRegistry` | 按逻辑模型命名空间隔离索引表、原生消费 vLLM msgpack ZMQ KV Events | 采用分桶平铺哈希适配共享池中间块独立淘汰，避免前缀树辅助映射 2–3× 内存开销 |
| **SGLang `#29173` / vLLM `#48501`** | `UnifiedSessionRefTracker`、`docs/research/vllm/kv-session-roadmap.md` | 单键 `session_id` 活跃前缀引用追踪与 D8 会话状态信号 | 用独立 `SessionTable` + `BlockRefTable` 实时计数由控制面按需查询，零异步队列状态漂移 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 运行代次 `incarnation` 与下线黑名单隔离原地重启 | 收窄黑名单仅拦截被新进程顶替的旧号，保留网络短抖动原号秒级重连能力，且用双单调编号分离 HBM 清空与 DRAM 池隔离 |

在 `kv-token 索引 Conductor` 内部采用**同进程物理分表（`HbmTable` ∥ `ChunkTable`）**而非合并单表，主要基于四条工程约束：
1. **写源与真值通道隔离**：`HbmTable` 仅接受推理引擎高频 ZMQ/HTTP 显存事件与 Router 2 秒推测占位；`ChunkTable` 仅接受 `kvcm 控制面` 写入与 `Mooncake Master` 淘汰/对账通知，物理分表杜绝双通道互相污染。
2. **双单调编号 O(1) 独立失效**：引擎触发 `AllBlocksCleared` 或 ZMQ `publisher_id` 重启时，仅推进 `hbm_slot_id` 即可在 O(1) 内失效该实例在 `HbmTable` 中的全部显存块，同节点 DRAM 共享池记录继续以不变的 `inst_id` 保持有效。
3. **10:1 基数差与 64 字节单缓存行对齐**：千万级共享池块中约九成已换出 HBM；分表后 `Digest32 + HbmRow` 与 `Digest32 + ChunkRow` 各自严格占满 1 条 64 B CPU 缓存行。若合并单表，每行需同时携带两套槽位数组、在途推测字段、池状态与二级介质位图，膨胀至 96–128 B 并跨越两条缓存行，千万块规模下凭空浪费 400–600 MiB 内存。
4. **独立淘汰策略与二级介质保护**：两表各自配置独立容量上限与 Clock 淘汰节奏，`ChunkTable` 的 GC 还需单独保护存活 L2 二级介质位图，分表实现简洁清晰且单次 `/query` 仍可通过同进程联合查表零额外 RPC 返回完整三层视图。

---

## 8. 参考链接

- [`kvcm-arch.svg`](kvcm-arch.svg)（KVCM 总体架构：`kv-token 索引 Conductor` 与 `集群管理` 位置关系）
- [`../cpp/index/README.md`](../cpp/index/README.md)（依赖安装、Ubuntu 与 openEuler/HCE 3.0 构建、启动参数与压测命令）
- [`../../docs/research/tair-kvcache/overview.md`](../../docs/research/tair-kvcache/overview.md)（阿里 Tair KVCM 架构总览）
- [`../../docs/research/llm-d/overview.md`](../../docs/research/llm-d/overview.md)（llm-d Router 精确块索引、推测索引与 ZMQ 事件管线）
- [`../../docs/research/kvcm-vs-oss.md`](../../docs/research/kvcm-vs-oss.md)（KVCM 与开源方案对比）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md) / [`D9-kv-services.md`](D9-kv-services.md)（管理面与控制面边界）
