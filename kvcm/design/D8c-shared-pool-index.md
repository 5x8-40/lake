# D8c：共享池管理面 C++ 统一索引设计

> **代码位置**：`kvcm/cpp/index/`（C++20 实现）。
> **适配基线**：Mooncake `v0.3.13.post1`（零修改 Mooncake 源码）、vLLM `0.30.0` / `vllm-ascend 0.30.0`（支持原生 ZMQ KV Events 与 32 字节链式 SHA-256 哈希值）、系统原生 `libzmq >= 4.3.4`（兼容 Ubuntu `libzmq3-dev 4.3.5` 与 openEuler/HCE 3.0 `zeromq-devel 4.3.4`）。

---

## 1. 这套索引解决什么问题

大模型推理服务里，同一段历史前缀的 KV 块可能同时分散在三个层级：
1. **L0 显存（HBM）**：正在执行推理的节点本地显存里，命中后几乎零搬迁、直接复用；
2. **L1 共享内存池（DRAM）**：本机 DRAM 或集群内其他节点的 Mooncake 共享 DRAM 池里，需要跨机 RDMA 拉取；
3. **L2 二级共享介质（3FS / NoF / Mooncake 冷层）**：已降层到共享磁盘或网络存储里，拉取带宽低于内存池、高于重新计算。

如果 Router 只看共享内存池、看不见各节点 HBM 现状和实时排队拥塞，就容易把请求送去「DRAM 里有、但 HBM 没命中且排队很长」的节点，或者在多条相同前缀请求并发到达时把它们全砸向同一台节点导致踩踏。

本服务（`kvcm_index_server`）作为单实例纯内存索引服务运行在管理面，一次查询就能给 Router 与调度器返回五类事实：
1. **三层前缀命中长度**：每个候选节点在 L0 HBM 已确认命中多少 token（`hbm_prefix_tokens`）、刚派发在途预计会命中的 token（`speculative_hbm_prefix_tokens`）、L1 本地 DRAM 命中多少 token（`local_dram_prefix_tokens`）、L1 共享池全局可拼齐多少 token（`pool_prefix_tokens`），以及综合 L0 + L1 + L2 无需重算的总前缀长度（`fillable_prefix_tokens`）。
2. **按来源切分的缺段补拉清单（`fetch_segments`）**：候选节点本地 HBM 没命中的块，按连续区间合并，逐段写明精确来源（`remote_dram`、`3fs`、`nof`、`local_disk`、`secondary_media`、`missing`、`unknown`），供执行侧按优先级补拉或重算。
3. **节点实时遥测（`candidates[].telemetry`）**：各候选节点当前排队 token 数、预估排队时延、HBM 占用率与网卡出口利用率，以及超过 5 秒未更新时的过期标记（`stale`），供预测 TTFT 路由公式直接计算。
4. **前缀热度与当前副本数（`prefix_hotness`）**：统计这段前缀最近有多热（最高分、平均分、最热块下标）以及最热块目前在 DRAM 池里有几份副本，辅助控制面识别单副本热点并触发跨节点热复制。
5. **会话亲和与块引用事实（`session`、`ref_counts`）**：当请求携带 `session_id` 时，随路返回上次执行节点、是否在线、前缀长度以及 D8 七态生命周期信息（`state`、`eta_ms`、`reuse_prob`）；当控制面按需核查某个块是否正被活跃会话使用时，通过 `POST /blocks/ref_counts` 直接返回实时引用计数。

---

## 2. 系统职责边界与双路隔离护栏

| 层 | 持有状态 | 职责 | 边界 |
|---|---|---|---|
| **KVCM 统一索引（本文，`kvcm/cpp/index/`）** | 实例目录 + 模型规格映射 + L0 `HbmTable` + L1/L2 `ChunkTable` + ZMQ 订阅器 + 节点遥测表 + 热度草图 + 会话表与块引用计数表 | 维护全集群三层位置视图、实时排队遥测、前缀热度与会话亲和；一次 HTTP 查询吐出选路与补拉所需的全部事实 | 纯内存无外挂依赖、每次启动生成随机 `service_boot_id`；只记录完整逻辑块状态，不存 TP/DP 分片数、物理 URI 或 segment；不做物理搬迁编排、保活租约与最终删池裁决 |
| **KVCM 控制面（`kvcm/kvcm/`）** | 实例拓扑、任务台账、保活租约 | 接收选路与治理意图，按各实例 TP 展开物理分片并调度 Mooncake copy / promote / remove；上报共享池就绪与对账状态 | 专注执行态，不持有全局前缀与 HBM 索引 |
| **推理引擎（vLLM / SGLang）** | 本地 HBM 显存与请求排队队列 | 通过 ZMQ PUB 推送 HBM 块增删与清空事件；定期上报节点排队与网卡遥测 | 零修改引擎推理主路径，沿用原生 ZMQ 协议 |
| **Mooncake Master** | 物理分片副本、segment、lease | 持有物理分片真值；全池最后一份副本移除时通知池侧下线；提供零副作用 Admin 抽查接口 | 零修改 Mooncake 源码 |

五条核心架构护栏：
1. **L0 HBM 与 L1/L2 共享池严格双路隔离**：引擎 ZMQ 事件、`/hbm/events`、`/hbm/snapshot`、`/hbm/speculative` 只允许修改 `HbmTable`；Mooncake 与二级介质接口（`/batch_mark_ready`、`/batch_remove_pool`、`/batch_apply_pool_status`、`/batch_invalidate_instance`）只允许修改 `ChunkTable`。两条通道彻底解耦，HBM 清空（`AllBlocksCleared`）绝不会误伤 DRAM 共享池记录，共享池淘汰也绝不会误删节点显存里的活块。
2. **实例双单调编号（`inst_id` 与 `hbm_slot_id` 独立递增）**：实例目录为每台在线实例分别维护 DRAM 编号 `inst_id` 和 HBM 编号 `hbm_slot_id`。当某台引擎触发 `AllBlocksCleared`、快照重建或 ZMQ `publisher_id` 变化时，只推进该实例的 `hbm_slot_id`，瞬间在 O(1) 时间内把该实例在 `HbmTable` 里的全部旧显存块屏蔽失效，同时保持 `inst_id` 不变，DRAM 共享池里的本机块不受任何影响。
3. **纯内存单实例设计，取消任何本地磁盘文件**：服务每次启动使用 OpenSSL 密码学随机数生成 32 位十六进制 `service_boot_id` 并在 `/healthz`、`/stats` 与各注册响应中返回。若索引服务自身重启，上游只需检测到 `service_boot_id` 变化即可重新注册实例与同步快照，彻底省去磁盘持久化状态文件的运维复杂度与权限故障面。
4. **网络短时抖动可原号重连，仅对被新进程顶替的旧号短期拉黑**：主动注销（`POST /instances/unregister`）只将实例移出在线集合，不再拉黑其运行代次 `incarnation`，网络闪断后同一进程可用原 `incarnation` 立即重连。只有当新启动的同名进程携带新 `incarnation` 顶替在线旧进程时，才将旧进程的 `(instance_name, old_incarnation)` 记入 300 秒短期黑名单，防止旧进程重启前在途发出的迟到写请求污染新进程状态。
5. **按逻辑块建索引，异构 TP 共用同一模型规格**：所有块表均以整段 `block_size` 个 token 的 32 字节链式 SHA-256 哈希值为键。Prefill（如 TP=2/4）与 Decode（如 TP=8）只要 `model_spec` 一致，共用同一张 `HbmTable` 与 `ChunkTable` 直接复用前缀。

---

## 3. 整体架构与内部组件说明

![KVCM C++ 共享池管理面统一索引架构图](kvcm-shared-pool-index-arch.svg)

服务内部按职责拆为 **2 个轻量目录 + 5 组核心状态组件 + 1 个原生 ZMQ 后台订阅器**，各表物理隔离、按分桶独立加锁，并由后台清理线程周期回收下线编号、过期行与过期会话：

### 3.1 实例目录（`InstanceDirectory`）

推理进程故障后常以同名原地重启，重启后原显存和本地内存状态全部清零。实例目录以 `(instance_name, incarnation)` 识别运行代次，为每次有效注册分配永不复用的 4 字节单调递增 DRAM 编号 `inst_id` 与 HBM 编号 `hbm_slot_id`（`0` 表示空槽）。

- **无锁写时复制快照**：注册、注销、推进 `hbm_slot_id` 属于低频变更，写锁内复制新只读 `Snapshot` 后原子发布，读路径通过线程本地缓存校验 `epoch` 即可无锁判活（编号跨度不超过 `1,048,576` 时自动物化为 O(1) 滑窗位图，超大跨度回退哈希集合）。
- **O(1) 隔离重启与清空**：同名换代重启同时更换 `inst_id` 与 `hbm_slot_id`；引擎 HBM 清空或快照重建只调用 `advance_hbm_epoch` 更换 `hbm_slot_id`；被顶替的旧代次进入默认 300 秒短期黑名单，超时由后台清理线程移除。

### 3.2 模型规格映射（`IndexEngine::models_`）

`model_spec` 是逻辑模型命名空间键（如 `"qwen3-v1-b128-bf16"`），保存 `model_id`、`kv_dtype`、`block_size`、`hash_seed` 等注册属性，并各自指向一对独立的 `HbmTable` 与 `ChunkTable`。重复注册相同配置幂等返回，属性冲突返回 HTTP `400`。

### 3.3 L0 显存块表（`HbmTable`，单行 32 字节）

每个 `model_spec` 独享一张 256 分桶平铺哈希表，专门记录逻辑块在各推理节点 HBM 中的**确认态**与**在途推测态**。编译期强制断言 `sizeof(HbmRow) == 32` 且 `sizeof(std::pair<Digest32, HbmRow>) == 64`（键值对正好占满 1 条 64 字节 CPU 缓存行）：

| 区域 | 字节偏移 | 宽度 | 字段 | 作用 |
|---|---:|---:|---|---|
| **Key（32 B）** | `0..31` | `32 B` | `Digest32` | 逻辑块 32 字节链式 SHA-256 哈希值（前 8 B 桶内直算、次 8 B 分桶路由） |
| **Value（32 B `HbmRow`）** | `0..15` | `16 B` | `inline_slots[4]`（`uint32_t[4]`） | 最多内联 4 个确认持有该块 HBM 副本的 `hbm_slot_id`，零堆分配 |
| | `16..23` | `8 B` | `overflow`（`unique_ptr<vector<uint32_t>>`） | 确认副本超 4 台时堆上按升序存放；副本回落至 `<= 4` 时搬回内联并立即释放堆内存 |
| | `24..27` | `4 B` | `spec_slot_id`（`uint32_t`） | 最近一次在途派发记录的目标节点 `hbm_slot_id`（防并发踩踏） |
| | `28..29` | `2 B` | `spec_deadline_mod`（`uint16_t`） | 推测态到期单调秒（对 65536 取模，默认 2 秒 TTL，环绕安全比较） |
| | `30` | `1 B` | `flags`（`uint8_t`） | 低 4 bit 存内联有效槽数 `0..4`，`bit 4` 标记推测槽是否激活 |
| | `31` | `1 B` | `referenced`（`ClockRef`） | 1 字节原子访问标记位，供分桶 Clock 淘汰零竞争使用 |

### 3.4 L1/L2 共享池块表（`ChunkTable`，单行 32 字节）

每个 `model_spec` 独享一张 256 分桶平铺哈希表，记录逻辑块在 L1 本地 DRAM、L1 共享池与 L2 二级共享介质中的可用状态。编译期同样断言 `sizeof(ChunkRow) == 32` 且键值对共 64 字节：

- **`PoolState`（`uint8_t`）**：`0 = kUnknown`（未知）、`1 = kAbsent`（确认共享 DRAM 池无副本）、`2 = kPresent`（确认共享 DRAM 池有副本）。
- **`MediaMask`（`uint8_t` 位掩码，`0..7`）**：`1 << 0 = kMediaDisk`（3FS 共享磁盘）、`1 << 1 = kMediaLocalDisk`（Mooncake 冷层提示）、`1 << 2 = kMediaNof`（NoF 网络存储），支持按位或叠加。
- **内存布局**：`inline_ids[4]`（16 B，最多内联 4 个本机 DRAM `inst_id`）+ `overflow`（8 B，超 4 副本自动溢出并支持回缩）+ `deadline_sec`（4 B 单调秒级 TTL，保护负缓存行）+ `revision`（1 B）+ `state_len`（1 B）+ `media`（1 B）+ `referenced`（1 B 原子 Clock 位）。

### 3.5 原生 ZMQ 订阅器（`ZmqKvEventSubscriber`，`libzmq >= 4.3.4`）

服务内置单后台轮询线程直接通过标准 `<zmq.h>` C API（兼容 `libzmq >= 4.3.4`，不依赖 `4.3.5` 独有符号，无需引入 `cppzmq` 或新增第三方子模块）订阅 vLLM / SGLang 引擎的 ZMQ PUB 端口：
- **协议解析零新增依赖**：复用已有 `nlohmann::json::from_msgpack` 解析标准 3 帧消息 `[topic, seq_big_endian_u64, msgpack_payload]`，同时兼容 vLLM tagged-array 与 tagged-map 两种 `EventBatch` 编码格式，自动过滤非 GPU 介质事件（仅接纳 `GPU` 或未声明介质字段的事件）。
- **双键桥接 LRU（32 字节 SHA-256 与 64 位整数哈希值双路接入）**：若引擎直接下发 32 字节 `bin` SHA-256 块哈希值，直接写入 `HbmTable`；若上游旧版引擎下发 64 位整型 `block_hash`，订阅器利用 `token_ids` + `parent_block_hash` 结合每订阅点独立的双键有界 LRU 实时还原 32 字节链式 SHA-256，并在收到 `BlockRemoved` 时自动按 64 位键反查出 32 字节哈希值完成精准清除。
- **序号跳变观测与 `publisher_id` 自动重启恢复**：按 `(endpoint, topic)` 追踪连续 `seq` 号，发现跳变自动累加 `seq_gaps` 指标；检测到 `publisher_id` 变更自动调用 `advance_hbm_epoch` O(1) 清空旧显存视图。
- **动态热管理**：支持启动参数 `--zmq-sub` 静态配置，也支持运行时调用 `POST /hbm/subscriptions/add`、`POST /hbm/subscriptions/remove` 与 `GET /hbm/subscriptions` 零重启增删订阅。

### 3.6 节点实时遥测表（`InstanceTelemetryTable`，`< 64 KiB`）

独立无锁写时复制快照表，以 `inst_id` 为键记录各推理节点上报的 `queued_tokens`、`est_queue_delay_ms`、`hbm_used_ratio`、`nic_egress_util` 与接收单调时间戳。查询热路径直接按本次已获取的实例目录无锁读取，超过 `telemetry_stale_ms`（默认 5000 ms）未更新自动置 `stale = true`，后台清理线程定期剔除已下线实例的遥测记录。整张表覆盖上千节点也仅占不到 `64 KiB`。

### 3.7 前缀热度草图（`HotnessSketch`，固定 `8 MiB`）

独立于 `ChunkTable` 的固定内存 4 行 × 4 位饱和计数器（`0..15`）Count-Min Sketch：
- **零内存膨胀**：无论块表扩展到 100 万块还是 1,000 万块，热度草图恒定占用 `8 MiB`（可通过 `--hotness-bytes` 调整），与 `ChunkTable` 零内存耦合。
- **读路径原子更新与周期半衰**：每次前缀查询对命中块执行无锁原子 CAS 自增（上限 15 不溢出）；后台清理线程每隔 `hotness_halflife_sec`（默认 300 秒）对全表字节执行一次右移减半（`>> 1`），自然淘汰历史旧热点。
- **直接服务热复制决策**：单次查询在 `prefix_hotness` 中直接输出该前缀的 `max_score`、`avg_score`、`hottest_block_idx` 以及最热块当前在 DRAM 池里的存活副本数 `hottest_block_pool_replicas`，让控制面一眼识别「热度高且仅剩 1 份副本」的热点前缀。

### 3.8 会话状态表（`SessionTable`）与块引用计数表（`BlockRefTable`）

- **`SessionTable`（64 分桶，纯单键 `session_id`）**：保存会话所属 `model_spec`、最近执行实例（`last_instance_name` + `last_inst_id`）、保序去重后的 `prefix_hashes`、TTL、以及 D8 七态生命周期字段（`state ∈ [0..6]`、`eta_ms`、`reuse_prob`）。支持 `merge_prefix = false`（覆盖/压缩精确 diff）与 `merge_prefix = true`（并行分叉增量并集）双语义。
- **`BlockRefTable`（64 分桶，纯事实实时计数）**：仅保存 `ref_count >= 1` 的活跃引用块，引用归零立即删除条目。已移除旧版异步事件队列与 `/sessions/drain_zero_ref` 接口，改为由控制面按需通过 `POST /blocks/ref_counts` 实时读取精确引用计数，彻底消除队列积压、消费者漏消费与状态漂移隐患。

---

## 4. 查询契约与三层计算语义

`POST /query` 与 `POST /query_by_hash` 在一次请求内完成三层位置查表、缺段归类、节点遥测读取、热度评估与可选会话快照汇总：

1. **三层命中口径（逐候选实例计算）**：
   - `hbm_prefix_tokens`：从块 0 起，该候选实例在 `HbmTable` 中**已确认连续命中**的 token 数。
   - `speculative_hbm_prefix_tokens`：从块 0 起，该候选实例在 `HbmTable` 中**已确认或 2 秒在途推测连续命中**的 token 数（恒满足 `>= hbm_prefix_tokens`）。
   - `local_dram_prefix_tokens`（兼容别名 `local_prefix_tokens`）：从块 0 起，该候选实例在 `ChunkTable` 本地 DRAM 中连续命中的 token 数。
   - `pool_prefix_tokens`（请求级全局值）：从块 0 起，L1 共享 DRAM 池中连续可用的 token 数。
   - `fillable_prefix_tokens`：从块 0 起，综合 L0 确认 HBM + L1 共享 DRAM + L2 二级介质（3FS / NoF / Mooncake 冷层）连续无需重算的总 token 数。
2. **缺段补拉清单（`fetch_segments`）**：
   - 仅当 `include_ranges = true` 时生成；跳过已在本地 HBM 确认命中的块，其余块按连续相同来源合并为半开区间 `[start, end)`，来源按优先级确定：
     1. 本机 DRAM 或共享 DRAM 池可用 → `remote_dram`（本机 DRAM 已由 `local_dram_prefix_tokens` 覆盖，需跨节点拉取或从池装入 HBM 时标为 `remote_dram`）；
     2. 仅二级介质可用 → 按位优先标注 `3fs`（`kMediaDisk`）、`nof`（`kMediaNof`）、`local_disk`（`kMediaLocalDisk`）或混合 `secondary_media`；
     3. 确认共享池与二级介质均无副本 → `missing`；
     4. 未收录 → `unknown`。
3. **响应不变量**：
   - `0 <= hbm_prefix_tokens <= speculative_hbm_prefix_tokens <= num_full_blocks * block_size`
   - `0 <= hbm_prefix_tokens <= fillable_prefix_tokens <= num_full_blocks * block_size`
   - `0 <= local_dram_prefix_tokens <= pool_prefix_tokens <= fillable_prefix_tokens <= num_full_blocks * block_size`

---

## 5. HTTP/1.1 JSON 接口全览

所有接口均基于 `cpp-httplib` 与 `nlohmann/json`，启用 `TCP_NODELAY`、Keep-Alive、16 MiB 请求体上限与 4096 队列上限。参数或格式错误返回 HTTP `400`，未找到返回 HTTP `404`。

| 分类 | 端点 | 核心入参 | 核心响应 |
|---|---|---|---|
| **三层联合查询** | `POST /query`、`POST /query_by_hash` | `decision_id?, model_spec, session_id?, candidates[], include_ranges?, token_ids[]` 或 `seq_hashes[]` | `service_boot_id, directory_epoch, pool_prefix_tokens, prefix_hotness, candidates[{hbm_prefix_tokens, speculative_hbm_prefix_tokens, local_dram_prefix_tokens, fillable_prefix_tokens, fetch_segments?, telemetry}], session?` |
| **L0 HBM 写入** | `POST /hbm/events` | `model_spec, instance_name, incarnation?, stored_hashes[], removed_hashes[], cleared?` | `applied_stored, applied_removed, cleared, hbm_slot_id, directory_epoch` |
| **L0 HBM 快照** | `POST /hbm/snapshot` | `model_spec, instance_name, incarnation?, hashes[]` | 自动推进 `hbm_slot_id` 实现 O(1) 替换旧显存视图，返回 `applied, hbm_slot_id` |
| **L0 在途推测** | `POST /hbm/speculative` | `model_spec, instance_name, hashes[], ttl_sec?（默认 2）` | `applied, hbm_slot_id, ttl_sec`（仅写推测槽，不污染确认槽） |
| **ZMQ 订阅管理** | `POST /hbm/subscriptions/add`、`POST /hbm/subscriptions/remove`、`GET /hbm/subscriptions` | `endpoint, model_spec, instance_name, topic_prefix?` | 订阅增删状态、各订阅点收包数、解码块数、序号跳变与重启统计 |
| **节点遥测上报** | `POST /instances/telemetry` | `instance_name, incarnation?, queued_tokens, est_queue_delay_ms, hbm_used_ratio, nic_egress_util` | `updated, inst_id, directory_epoch` |
| **L1/L2 池写入与对账** | `POST /batch_mark_ready`、`POST /batch_apply_pool_status`、`POST /batch_invalidate_instance`、`POST /batch_remove_pool` | `model_spec, instance_name?, digests[], media?, clear_media?, ttl_sec?` | 仅操作 `ChunkTable`（支持 `clear_media` 精细清理二级介质位） |
| **会话与块引用** | `POST /sessions/upsert`、`POST /sessions/get`、`POST /sessions/delete`、`POST /blocks/ref_counts` | `session_id, model_spec?, prefix_hashes?, merge_prefix?, state?, eta_ms?, reuse_prob?, ttl_sec?` | 会话视图与精确 `ref_counts[]`（已彻底移除异步零引用队列端点） |
| **目录与规格管理** | `POST /instances/register`、`POST /instances/unregister`、`POST /models/register` | `instance_name, incarnation` / `model_spec, block_size, hash_seed, kv_dtype` | `inst_id, hbm_slot_id, service_boot_id, directory_epoch` |
| **健康与统计** | `GET /healthz`、`GET /stats` | — | `service_boot_id`、各模型 `ChunkTable`/`HbmTable` 行数与溢出数、ZMQ 统计、热度草图内存与半衰次数、遥测数、会话与引用块数、进程 RSS |

---

## 6. 仿真收益场景逐项对照验收表 + 实测成本账单

### 6.1 仿真收益场景逐项对照验收表

| 编号 | 仿真核心收益场景 | 所需管理面索引能力 | 本次 C++ 索引落地实现 | 验证状态 |
|---|---|---|---|---|
| **S1** | **三层位置感知的预测 TTFT 路由** | 一次查询区分 L0 HBM、L1 本地 DRAM、L1 共享池与 L2 二级介质，避免只看池命中导致选错高搬迁代价节点 | `HbmTable`（32 B）+ `ChunkTable`（32 B）联合评估，单次 `/query*` 返回 `hbm_prefix_tokens`、`local_dram_prefix_tokens`、`pool_prefix_tokens`、`fillable_prefix_tokens` | 已通过单测 + HTTP 全量压测 |
| **S2** | **高并发同前缀请求防踩踏** | Router 派发尚未完成 Prefill 时，后续并发请求需感知在途占位，避免全部拥堵到同一节点 | `HbmRow` 内置单槽 2 秒在途推测位与 `POST /hbm/speculative`，查询返回 `speculative_hbm_prefix_tokens`，2 秒后自动失效且不污染确认态 | 已通过单测 + TSan 并发压测 |
| **S3** | **缺段按来源精细补拉与代价估算** | 告知执行侧本地缺失块该从远端 DRAM、3FS 还是 NoF 拉取，减少无谓重算或跨源探测 | `include_ranges=true` 返回连续合并的 `fetch_segments[]`，逐段标注 `remote_dram` / `3fs` / `nof` / `local_disk` / `secondary_media` / `missing` / `unknown` | 已通过单测 + HTTP 压测 |
| **S4** | **排队拥塞与网卡出口热避让** | 命中再高如果节点排队过长或网卡打满，TTFT 仍会劣化；选路需同步读取实时负载 | 独立无锁 `InstanceTelemetryTable` + `POST /instances/telemetry`，随路返回 `candidates[].telemetry` 及 5 秒自动 `stale` 标记 | 已通过单测 + 压测 |
| **S5** | **热点前缀识别与跨节点热复制** | 识别频繁访问且全池副本数偏少的热前缀，驱动控制面主动多副本复制分散网卡读热点 | 固定 8 MiB `HotnessSketch`（4×4 位饱和计数 + 300 秒半衰），单次查询输出 `prefix_hotness`（最高/平均热度 + 最热块当前 DRAM 副本数） | 已通过单测 + 压测 |
| **S6** | **原生对接 vLLM / SGLang HBM 实时事件流** | 无需外部消息中间件即可低延迟同步引擎 HBM 块增删与清空，并兼容 32 字节 SHA-256 与 64 位整数哈希值 | 内置 `ZmqKvEventSubscriber`（标准 `<zmq.h>` C API，兼容 `libzmq >= 4.3.4`，复用 `nlohmann::json::from_msgpack` + 双键 LRU + `publisher_id` 自动换号清空） | 已通过真实 `ZMQ_PUB -> SUB` 端到端测试与解码基准（209 万块/秒） |
| **S7** | **多轮 Agent 会话亲和、上下文压缩与无队列引用核查** | 追踪会话最近执行节点、D8 七态信号与活跃前缀引用，防止压缩或并发分叉误删共享块 | 单键 `SessionTable`（`merge_prefix` 覆盖/并集双语义）+ `BlockRefTable` 实时计数（`POST /blocks/ref_counts`），彻底删除旧版异步零引用队列 | 已通过单测 + TSan 零竞争压测 |
| **S8** | **实例重启隔离、HBM 清空隔离与网络短抖动自愈** | HBM 清空不误伤 DRAM 池；节点闪断注销后可原号重连；旧进程迟到写绝不污染新进程；服务重启可被上游立即可察 | 双单调编号（`inst_id` / `hbm_slot_id`）+ 仅顶替旧号进 300 秒黑名单 + 随机 `service_boot_id` + 零本地磁盘文件 | 已通过 Churn 41 万次混合压测（0 违规、4,096 溢出 100% 回缩） |

### 6.2 实测成本账单

测试环境：4 vCPU Intel Xeon `x86_64`（`g++ 13.3.0`，C++20 Release `-Wall -Wextra -Wpedantic -Werror`，`KVCM_ENABLE_ZMQ=ON`），同一进程内同时装载 **100 万条 `ChunkTable` + 10 万条 `HbmTable` + 10 万条 `SessionTable`（20 万活跃引用块）+ 8 MiB `HotnessSketch` + 节点遥测表 + ZMQ 订阅器**。三套构建门禁（Release `ZMQ=ON/OFF`、ASan+UBSan、TSan）全量 9/9 测试套件通过。

#### 内存成本账单

| 组件 | 测试规模 | 实测内存占用 | 单条均摊成本 | 放缩至 1,000 万池块 + 100 万 HBM + 10 万会话预估 |
|---|---|---:|---:|---:|
| `ChunkTable`（L1/L2，256 分桶） | 1,000,032 块 | `81.84 MiB` | `85.82 B/块` | `~818 MiB` |
| `HbmTable`（L0 显存，256 分桶） | 100,032 块 | `7.23 MiB` | `75.79 B/块` | `~72 MiB` |
| `HotnessSketch`（4×4 位） | 全集群固定 | `8.00 MiB` | 固定上限 | `8 MiB`（恒定） |
| `InstanceTelemetryTable` | 8–1,000 实例 | `< 0.06 MiB` | `~64 B/实例` | `< 0.1 MiB` |
| `SessionTable + BlockRefTable`（64 分桶） | 100,000 会话 / 200,002 引用块 | `40.43 MiB` | `423.98 B/会话` | `~40 MiB` |
| **合计常驻内存（RSS）** | **100 万池 + 10 万 HBM + 10 万会话** | **`~137.5 MiB`** | — | **`~970 MiB`（< 1 GiB）** |

#### 延迟与吞吐成本账单（32 块 = 4,096 token，8 候选实例，三层 + 遥测 + 热度全开，`Errs = 0`）

| 测试项 | 并发度 | 实测吞吐 | P50 延迟 | P99 延迟 |
|---|---:|---:|---:|---:|
| 进程内 `query_by_hash`（三层 + 遥测 + 热度） | 1 / 4 | `160,127` / `196,767 QPS` | `0.006` / `0.021 ms` | `0.006` / `0.027 ms` |
| 进程内 `query_by_hash`（三层 + `fetch_segments`） | 1 / 4 | `150,789` / `192,292 QPS` | `0.006` / `0.021 ms` | `0.010` / `0.028 ms` |
| 进程内 `query_tokens`（含 SHA-256，三层全开） | 1 / 4 | `19,565` / `61,715 QPS` | `0.051` / `0.065 ms` | `0.056` / `0.072 ms` |
| 进程内 `session_get` / `session_upsert` / `ref_counts(32)` | 16 / 1 / 1 | `643.6 万` / `268.3 万` / `123.0 万 QPS` | `0.001 ms` | `0.001 ms` |
| HTTP `/query_by_hash`（三层 + 遥测 + 热度） | 1 / 4 / 8 | `7,388` / `26,441` / `27,064 QPS` | `0.133` / `0.150` / `0.295 ms` | `0.170` / `0.166` / `0.453 ms` |
| HTTP `/query_by_hash`（三层 + `fetch_segments`） | 4 / 8 | `24,746` / `25,774 QPS` | `0.157` / `0.309 ms` | `0.295` / `0.558 ms` |
| HTTP `/hbm/events`（32 块/批） | 4 | `57,172 req/s`（`183 万块/秒`） | `0.066 ms` | `0.113 ms` |
| **ZMQ 事件解码 + `HbmTable` 写入（单线程，16 块/批）** | **1** | **`130,880 批/秒`（`209.4 万块/秒`）** | **`0.0076 ms/批`** | — |
| 动态重启 + 扩缩 + 后台清理压测（`--mode churn`） | 混合 | `413,208` 查询、`45,528` 过期写拦截 | — | **`0` 违规，4,096 溢出 100% 回缩** |

> 注：昇腾 Kunpeng 920 (`aarch64`, HCE 3.0) 192 核实机复测将随 `zeromq-devel 4.3.4` 安装后同口径补录。

---

## 7. 协议兼容与开源实现对照

### 7.1 协议兼容基线

- **vLLM 0.30.0 链式 SHA-256 哈希**：`VllmChainHasher` 严格复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`BINUNICODE` 阈值规则、`MEMOIZE`），结合 OpenSSL 3.0+ `EVP_MD_fetch` 硬件加速（x86_64 SHA-NI / aarch64 ARMv8 Crypto），与 `vllm 0.30.0` / `vllm-ascend 0.30.0` 逐字节一致。
- **vLLM / SGLang ZMQ KV Events**：原生对接标准 3 帧 `[topic, seq_be64, msgpack]` 协议，兼容数组/字典双编码格式与 32 字节 SHA-256 / 64 位整数双键模式。
- **Mooncake `v0.3.13.post1`**：零源码修改，完整兼容 Admin `GET /batch_query_keys` 低频抽样对账与二级介质标记。

### 7.2 开源参考对照

| 参考项目 | 源码符号 / 文档位置 | 借鉴内容 | 本服务的取舍与演进 |
|---|---|---|---|
| **阿里 Tair KVCM** | `kv_cache_manager/meta/meta_local_backend.h::MetaLocalBackend`、`meta_indexer.h::MetaIndexer` | 256 分桶平铺哈希、小集合内联 + 大集合溢出自动回缩、无反向索引、靠读门控与后台渐进清理 | 去掉物理 URI 与 `LocationSpec`（从 320–400 B/行压缩到 32 B/行），并拆分出同等紧凑的 L0 `HbmTable` |
| **llm-d Router (EPP)** | `pkg/kvcache/kvblock/index.go`、推测索引（TTL 2 s）与 ZMQ 事件管线（见 `docs/research/llm-d/`） | 2 秒在途推测态防并发踩踏、`seq` 跳变观测与基于 ZMQ PUB/SUB 的事件订阅管线 | 将在途推测位直接折叠进 32 B `HbmRow` 零额外分表开销，同时结合共享 DRAM 池与 L2 二级介质形成统一三层返回 |
| **NVIDIA Dynamo Router** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`、`registry.rs::IndexRegistry` | 按逻辑模型命名空间隔离索引表、原生消费 vLLM msgpack ZMQ KV Events | 采用分桶平铺哈希适配共享池中间块独立淘汰，避免前缀树辅助映射 2–3× 内存开销 |
| **SGLang `#29173` / vLLM `#48501`** | `UnifiedSessionRefTracker`、`docs/research/vllm/kv-session-roadmap.md` | 单键 `session_id` 活跃前缀引用追踪与 D8 会话状态信号 | 用独立 `SessionTable` + `BlockRefTable` 实时计数替代异步零引用队列，由控制面按需查询，零状态漂移 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 运行代次 `incarnation` 与下线黑名单隔离原地重启 | 收窄黑名单仅拦截被新进程顶替的旧号，保留网络短抖动原号秒级重连能力，且用双单调编号分离 HBM 清空与 DRAM 池隔离 |

---

## 8. 参考链接

- [`../cpp/index/README.md`](../cpp/index/README.md)（依赖安装、Ubuntu 与 openEuler/HCE 3.0 构建、启动参数与压测命令）
- [`../../docs/research/tair-kvcache/overview.md`](../../docs/research/tair-kvcache/overview.md)（阿里 Tair KVCM 架构总览）
- [`../../docs/research/llm-d/overview.md`](../../docs/research/llm-d/overview.md)（llm-d Router 精确块索引、推测索引与 ZMQ 事件管线）
- [`../../docs/research/kvcm-vs-oss.md`](../../docs/research/kvcm-vs-oss.md)（KVCM 与开源方案对比）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md) / [`D9-kv-services.md`](D9-kv-services.md)（管理面与控制面边界）
