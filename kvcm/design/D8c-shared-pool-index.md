# D8c：共享池管理面 C++ 三表去分片前缀索引

> **定位**：KVCM 管理面共享池逻辑块命中索引的 C++17 商业级定型设计与实现说明（代码位于 `kvcm/cpp/index/`）。
> **架构基线**：零修改 Mooncake（基线 `v0.3.13.post1`）；对标阿里 Tair KVCM（`alibaba/tair-kvcache`）的平铺分桶哈希、内联/溢出压实与无反向索引后台 CAS 清扫路线。

---

## 1. 三层职责边界与去分片原则

同一个前缀的 KV 块可能分散在多台实例的共享 DRAM 池或二级介质（3FS / 本地盘 / NoF）中。Router 选路时只需回答两个问题：
1. 每个候选实例从头连续本地命中多少 token（`local_prefix_tokens`）？
2. 池内可拼齐多少 token（`pool_prefix_tokens`）、该候选可补齐多少 token（`fillable_prefix_tokens`），以及按**逻辑块**聚合的差集区间（`ranges`）？

为避免管理面索引背负物理分片爆炸和跨系统耦合，严格划分三层边界：

| 层 | 持有状态 | 职责 | 明确不管什么 |
|---|---|---|---|
| **管理面索引**（本文，`kvcm/cpp/index/`） | 逻辑块摘要 → 实例集合 + 池状态 + 介质位图 | 回答逻辑块级命中长度与块级 `ranges`；维护实例生命周期、ABA 隔离与后台清扫 | **去 TP 分片（无 `F` / 无 `slice_count`）**、**去物理 URI / segment**、**去 `session_id`** |
| **KVCM 控制面**（`kvcm/kvcm/`） | 实例拓扑、任务台账、保活注册表 | 承接 Router 下发的实例级 intent；按 `tp_size / put_step` 展开物理分片并调度 Mooncake copy/promote；完成后上报实例级 `READY` 或读 miss | 不做在线高并发前缀选路查询 |
| **Mooncake Master**（零修改） | 物理分片副本、segment、lease、全局副本计数 | 持有物理分片真值；最后一份副本移除时发布全局 `removed` 事件；提供零副作用 Admin `/batch_query_keys` 供低频抽查 | 不改源码、不承担前缀/路由语义 |

**为什么去分片后不丢池级跨实例命中？**
- 异构 TP 不可复用时，直接以 `layout_id` 分表隔离，不在单行内维护 `F` 个切片槽；
- 单实例读 miss 只清除该块的对应 `inst_id`（不动 `pool_state`），避免误伤其他实例的完整副本；
- 只有收到 Mooncake Master 全局 `removed`（全池最后一份副本移除）或低频 Admin 抽查确认全池缺失时，才把 `pool_state` 置为 `Absent` 并清空实例槽。

---

## 2. 数据结构选型与业界参考对照

在「单请求按前缀链顺序点查 + 单块哈希事件独立更新/驱逐」的语义下，**平铺分桶哈希表**显著优于前缀树：
- 共享池允许任意中间块被独立驱逐，不能像引擎本地 Radix Tree 那样做断块级联删子树；
- 池事件只给单块摘要，不提供父哈希；若用前缀树，需在树外再挂一张全量哈希表造成 2–3× 内存开销，且热点公共前缀集中在根节点引发锁竞争。

与业界开源实现的显式对照（按 `docs/research/` 与上游源码核验）：

| 参考实现 | 代码符号锚点 | 直接借鉴点 | 关键差异与本设计取舍 |
|---|---|---|---|
| **阿里 Tair KVCM** | `src/master/meta/meta_local_backend.h::LocalLocationStore` / `MetaMemCacheItem`；`docs/design/meta_location_item_memory_compaction.md`；`docs/design/report_event_snapshot_uri_version.md`；`docs/design/event_report_background_gc.md` | 坚定采用平铺分桶哈希 + `std::shared_mutex`；内联槽 + 懒溢出堆分配并在回落后**主动释放降回内联**；明确**拒绝反向索引**，用读门控 + 后台周期 CAS 清扫；`HOST_DOWN` tombstone 防滞后事件复活 | Tair KVCM 是数据面物理元数据权威，必须存 `LocationSpec`（TP/PP）与物理 URI（320–400 B/key）；我们下沉物理分片给控制面与 Mooncake，单块仅 **32 B `ChunkRow`**（含 Key 共 **64 B**，实测净增 **88.8 B/块**） |
| **NVIDIA Dynamo FlashIndexer** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`；`lib/router/protocol/src/worker.rs::WorkerWithDpRank`；`lib/router/kv-indexer/src/registry.rs::IndexRegistry` | 路由索引彻底去 TP 分片；按 `CacheSemanticsId`（即 `layout_id`）强隔离；小扇出内联 + 大扇出溢出 | Dynamo 默认 CRTC 前缀树依赖引擎连续事件流且需每 worker 反向表 `LaneLookup`；我们共享池独立驱逐 + 零反向索引，平铺分桶更干净 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 严格递增 `incarnation` + `_departed` tombstone 免疫原地重启 ABA | LMCache `KeyDirectory` 把 `kv_rank` 编进 `ObjectKey` 且维护 `_l1_keys_by_instance` 反向索引；我们去 rank 分片、无反向索引 |

---

## 3. C++ 三表架构（零反向索引）

所有状态集中在三张表内，**不建任何「实例 → 块」反向索引**：

```text
HTTP JSON 请求 (/query, /query_by_hash, /batch_query, /batch_mark_ready, ...)
       │
       ├──► 表 1: InstanceDirectory  (COW 不可变快照 + 原子切换, 无锁 O(1) 判活)
       │           instance_name + incarnation ──► 单调永不复用 uint32 inst_id
       │           live_set (滑窗位图) + tombstone + 持久化高水位
       │
       ├──► 表 2: LayoutRegistry     (layout_id ──► 独立 ChunkTable)
       │           隔离 model + block_size + hash_seed + 不可复用 TP 布局
       │
       └──► 表 3: ChunkTable         (默认 256 分桶 std::shared_mutex + ankerl::unordered_dense)
                   Key:   Digest32 (32 B SHA-256, 前 8 B 桶内零二次哈希, 次 8 B 分桶路由)
                   Value: ChunkRow (32 B 紧凑结构, Key+Value = 64 B 恰占 1 条 Cache Line)
                          ├── inline[4] (16 B, 95%+ 块零堆分配, 写时覆写死槽)
                          └── overflow  (堆上有序 uint32[], 清理回落 <=4 自动缩回 inline 并释放)
                   + 分桶 Clock 淘汰 + 后台两阶段 CAS 慢巡检 GC
```

### 3.1 表 1：`InstanceDirectory`（`include/kvcm_index/instance_directory.h`）

- **COW 不可变快照 + 原子指针切换**：每次注册/注销在写互斥锁内浅拷贝构建新 `Snapshot` 并通过 `std::atomic_store_explicit(..., release)` 发布；查询和分桶写前判活仅一次 `acquire` 读快照，热路径完全无锁。
- **单调递增、永不复用的 `uint32_t inst_id`**：`0` 保留作空槽哨兵，有效 ID 从 `1` 起严格递增。
- **滑窗位图 `is_live(inst_id)`**：在 `Snapshot` 构建时计算 `[min_live_id, max_live_id]`，跨度 `<= 1,048,576`（`<= 128 KiB`）时物化为紧凑 `std::vector<uint64_t>` 位图，热路径 `is_live()` 退化为两次整数比较 + 一次位测试（~1 ns）；超大跨度自动回退 `live_set` 哈希表。
- **原地重启 ABA 免疫 + 短期 `tombstone`**：
  - 按 `(instance_name, incarnation)` 鉴权。同 `incarnation` 重复注册幂等返回原 `inst_id`；同名不同 `incarnation`（Pod 原地重启）立即分配新 `inst_id`，旧 `inst_id` 移出 `live_set` 并进入 `tombstone`（默认 TTL 300s）。
  - 旧 `incarnation` 滞后到达的 `unregister` 被忽略（不会误删新实例）；旧 `inst_id` 或旧 `incarnation` 滞后到达的 `READY` 被拒绝。
- **高水位持久化**：配置 `--high-water-path` 后，每次分配新 `inst_id` 经 `.tmp` + `fsync` + `rename` 原子落盘 `next_inst_id` 与 `manager_epoch`，索引进程重启后续增，彻底杜绝反向 ABA。

### 3.2 表 2：`LayoutRegistry`（`include/kvcm_index/layout_registry.h`）

- 将 `layout_id`（编码模型、版本、`block_size`、`hash_seed`、不可复用 TP 布局）路由到各自独立的 `ChunkTable`。
- 由 `std::shared_mutex` 保护，读路径极低开销；支持显式 `POST /layouts/register` 或按默认参数自动建表。

### 3.3 表 3：`ChunkTable` 与 32 B `ChunkRow`（`include/kvcm_index/chunk_table.h`）

- **分桶平铺哈希表**：默认 `256` 桶（可配置任意 2 的幂），每桶 64 B Cache Line 对齐的 `std::shared_mutex` + `ankerl::unordered_dense::map<Digest32, ChunkRow, Digest32Hash>`。
- **零二次散列**：`Digest32` 本身是 SHA-256 摘要，前 8 B 通过 `using is_avalanching = void;` 直接作为 `unordered_dense` 桶内哈希，次 8 B（偏移 `8..15`）作为分桶路由，两个 64 位字统计完全独立。
- **精确 32 B `ChunkRow`（`Key 32 B + Value 32 B = 64 B`，恰占 1 条 Cache Line）**：

```text
Offset  Size  Field           Semantics
0       4 B   revision        单调修订号（写/失效/移除递增，Admin CAS & GC 校验）
4       4 B   deadline_sec    单调秒级 TTL（0 = 永不过期，>=1 = 到期单调秒）
8       2 B   len             当前槽内 inst_id 数量（Inline: 0..4, Overflow: >4）
10      1 B   pool_state      0=Unknown, 1=Absent(确认无), 2=Present(确认有)
11      1 B   media           位掩码：bit0=disk/3FS, bit1=local_disk, bit2=nof
12      1 B   flags           bit0=kRowFlagOverflow (0=Inline, 1=Overflow)
13      1 B   referenced      1 B 原子 Clock 访问标记（shared_lock 读路径无竞争置位）
14      2 B   reserved        预留（后续混合注意力 / SWA checkpoint 标记）
16     16 B   slots_ union    Inline:   uint32_t inline_ids[4]  (零堆分配)
                              Overflow: { uint32_t* ptr; uint32_t cap; uint32_t pad; }
```

- **内联 / 溢出与自动回缩机制**：
  - **内联态（`len <= 4`）**：覆盖 95%+ 普通块，零堆分配。写时单趟扫描 4 槽顺路剔除死 `inst_id` 并就地覆写空槽；仅当 4 个已有槽全活且写入第 5 个活实例时才升级为堆上有序 `uint32_t[]`（初容量 8，倍增）。
  - **溢出态自动回缩**：无论是写时顺路压实、`batch_invalidate_instance`、`batch_remove_pool` 还是后台 GC，只要清理后存活 `inst_id` 数 `<= 4`，立即把元素搬回 `inline_ids[4]` 并 `delete[]` 释放堆内存，杜绝「曾变热、永背堆」空洞。
- **分桶 Clock 淘汰**：利用 `ankerl::unordered_dense::map::values()` 底层连续数组，零链表指针开销；每桶达到 `max_per_shard` 时沿 `clock_hand` 优先回收过期/无活副本的死行，再按二次机会（清 `referenced`）淘汰冷块。
- **后台两阶段 CAS 慢巡检 GC**：
  - 后台线程按分桶低速轮转，每次取小批（默认 `64` 行）；
  - **阶段 1（`shared_lock`）**：只读扫描记录有死 `inst_id`、过期或全空的脏行 `(digest, expected_revision)`；**干净分桶全程不拿写锁，零阻塞读流量**；
  - **阶段 2（`unique_lock`）**：仅对脏行复核 `row.revision == expected_revision` 并对照最新 `Snapshot` 剔除死 ID、触发溢出回缩、删除过期/死行；若期间有并发新写导致 `revision` 变化，CAS 直接跳过防误删。

---

## 4. 并发安全底线

1. **分桶写锁内二次判活**：`batch_mark_ready` 在拿到每个 Table 3 分桶 `unique_lock` 后，重新抓取最新 `InstanceDirectory::Snapshot` 做二次 `is_live(inst_id)` 校验；已下线或进入 tombstone 直接放弃写入，防止滞后 `READY` 写脏刚被 `batch_remove_pool` 清掉的 `pool_state`。
2. **批量操作按分桶分组加锁**：所有批量写/删接口先在锁外按 `shard_id` 排序分组，再按升序分桶号逐桶加一次 `unique_lock` 批量完成，无死锁且极大摊薄锁开销。
3. **读路径零堆分配 + 原子 Clock 标记**：`probe_block` 在分桶 `shared_lock` 内复用栈缓冲直接输出各候选本地命中，并用 `check-before-store` 的 1 B `std::atomic<uint8_t>` 更新 `referenced`，通过 ThreadSanitizer 严格验证无数据竞争。

---

## 5. HTTP/1.1 JSON 接口契约

原生多线程 C++ HTTP 服务（`cpp-httplib` + `nlohmann/json`，强制开启 `TCP_NODELAY` 与 Keep-Alive，彻底消除 Nagle + Delayed ACK 尾延迟）。响应已**彻底移除 `slice_count` 与 TP 切片掩码**。

| 分类 | 端点 | 核心入参 | 核心响应 |
|---|---|---|---|
| **查询** | `POST /query` | `decision_id?, layout_id, candidates[{instance_name, incarnation?}], include_ranges?, token_ids[]` | `decision_id, layout_id, directory_epoch, block_size, pool_prefix_tokens, candidates[{instance_name, incarnation, status, local_prefix_tokens, fillable_prefix_tokens, ranges[{start, end, state, media}]}]` |
| **查询** | `POST /query_by_hash` | 同上，将 `token_ids` 换为 64-hex `seq_hashes[]` | 同上 |
| **批量查询** | `POST /batch_query` | `queries: [Query \| QueryByHash, ...]` | `directory_epoch, results: [...]`（整批复用同一份 `InstanceDirectory` 快照） |
| **写入** | `POST /batch_mark_ready` | `layout_id, instance_name/inst_id, incarnation?, digests[], media?, ttl_sec?` | `applied, skipped_dead, inst_id, directory_epoch` |
| **对账** | `POST /batch_apply_pool_status` | `layout_id, items[{digest, expected_revision?, pool_state, media?, ttl_sec?}]` | `applied, stale`（带 `expected_revision` 时执行 CAS） |
| **单实例失效** | `POST /batch_invalidate_instance` | `layout_id, instance_name/inst_id, incarnation?, digests[]` | `updated, not_found`（只清该 `inst_id`，不动 `pool_state`） |
| **全池移除** | `POST /batch_remove_pool` | `layout_id, digests[], ttl_sec?` | `removed, not_found`（置 `pool_state=absent`、清全实例槽、递增 `revision`） |
| **实例注册** | `POST /instances/register` | `instance_name, incarnation` | `instance_name, incarnation, inst_id, replaced_inst_id, directory_epoch, reused_existing` |
| **实例注销** | `POST /instances/unregister` | `instance_name, incarnation?` | `unregistered, inst_id, directory_epoch` |
| **布局注册** | `POST /layouts/register` | `layout_id, model_id?, block_size?, hash_seed?, num_shards?, max_chunks?` | 规范化后的布局配置 |
| **运维** | `GET /healthz` / `GET /stats` | — | 健康态 / 总块数、内联块数、溢出块数、活实例数、tombstone 数、GC 回收计数、进程 RSS 等 |

**`ranges` 状态枚举与不变量**：
- 逻辑块本地命中不写入 `ranges`；非本地块按连续相同 `(state, media)` 合并为半开区间 `[start, end)`，其中 `state ∈ {"remote", "media_only", "missing", "unknown"}`，`media` 为 1 B 位掩码（`1=disk, 2=local_disk, 4=nof`）。
- 仅长度模式（`include_ranges=false`）在首次池 miss 即早停；`/query` 在该模式下采用 `8 → 16 → 32 → ... → 512` 块按需倍增批算 SHA-256，避免对已 miss 的长提示做多余哈希。
- 严格满足 `0 <= local_prefix_tokens <= fillable_prefix_tokens <= pool_prefix_tokens <= num_full_blocks * block_size`。

---

## 6. 已实机核验的协议兼容性基线（保留自 Kunpeng 920 实测）

1. **vLLM 0.30.0 链式 SHA-256 键格式（已逐字节对齐）**：
   - `VllmChainHasher` 内置精确复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`SHORT_BINUNICODE`/`BINUNICODE`、`SHORT_BINBYTES`、`BININT1/BININT2/BININT/LONG1`、`EMPTY_TUPLE`/`TUPLE1..3`/`MARK..TUPLE`、`MEMOIZE`）与 OpenSSL `EVP_MD_CTX` SHA-256（x86_64 SHA-NI / Kunpeng 920 ARMv8 Crypto 硬件加速）。
   - 默认 `hash_seed="vllm-none-hash"`（对应未设 `PYTHONHASHSEED`），同时支持 `"0"`（对应 `PYTHONHASHSEED=0`）。
   - 对 `range(256)`、`B=128` 的两块摘要与上游 vLLM 0.30.0 实机值逐字节一致（纳入 CI 单元测试门禁）：
     - `seed="vllm-none-hash"`：`dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02`、`6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770`
     - `seed="0"`：`de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301`、`e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678`
2. **Mooncake `v0.3.13.post1` Admin 与事件兼容性（零修改 Mooncake）**：
   - Admin `GET /batch_query_keys`（零副作用、不续租、不触发 SSD 晋升）与 `GET /get_segments_detail` 字段全部兼容，可直接用于低频抽样对账写入 `POST /batch_apply_pool_status`。
   - 预编译 `mooncake_master` 若未开 ZMQ 发布器，装 `libzmq` 开发包并以 `-DENABLE_KV_EVENTS=ON` 重编即可，无需修改 Mooncake 源码。

---

## 7. 性能验证与 Kunpeng 920 实机压测指引

### 7.1 云端 4 vCPU x86_64 实测（1,000,032 块 × 256 桶 × 8 候选 × 32 块/请求）

与原 Python 分片原型（Kunpeng 920 实测，100 万块 × 8 切片）对比：

| 指标 | 旧 Python 分片版（单进程 / 8 进程） | 新 C++ 三表去分片版（单进程，4 vCPU VM） | 改善 |
|---|---|---|---|
| **100 万块进程 RSS** | 555.7 MiB（547 B/块）；8 进程 4.34 GiB | **89.96 MiB 总计 / 84.71 MiB 净增（88.83 B/块）** | **−6.2×**（单进程即可抗高并发） |
| **`/query_by_hash` (len) 8c** | 单进程 9.77 ms；8 进程 4,568 QPS / P99 3.84 ms | **42,086 QPS / P50 0.188 ms / P99 0.294 ms** | **9.2× QPS，P99 降 13×** |
| **`/query_by_hash` (ranges) 8c** | 单进程 21.46 ms；8 进程 P99 75.25 ms（GC 尖刺） | **40,300 QPS / P50 0.196 ms / P99 0.344 ms** | **彻底消除 GC 尖刺（降 218×）** |
| **`/query_by_hash` 16c** | 8 进程 6,863 QPS / P99 6.35 ms (len) / 114.39 ms (ranges) | **42,222 QPS / P99 0.722 ms (len) · 38,641 QPS / P99 0.833 ms (ranges)** | 均远低于 3 ms 路由预算 |
| **`/query` (4,096 tok) 8c** | 8 进程 4,079 QPS / P99 4.51 ms (len) / 7.79 ms (ranges) | **8,735 QPS / P99 1.495 ms (len) · 8,815 QPS / P99 1.439 ms (ranges)** | 4 vCPU 满载下仍稳压 < 1.5 ms |
| **动态扩缩 + ABA + GC 压测** | — | 623,632 查询 · 44,880 过期写拦截 · **0 ABA 违规** · 4,096 溢出块 100% 自动回缩内联 | Release + ASan + TSan 全绿 |

### 7.2 昇腾 Kunpeng 920 (`aarch64`) 离线编译与压测命令

所有 C++ 第三方单头文件（`ankerl::unordered_dense`、`cpp-httplib`、`nlohmann/json`）已内置在 `kvcm/cpp/index/third_party/`，Kunpeng 920 上只需 `g++`、`cmake` 与 `libssl-dev` / `openssl-devel` 即可离线编译运行：

```bash
# 1. Release 编译并运行单元测试（含 vLLM 0.30.0 双种子对拍）
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/kvcm-index-release -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-release --output-on-failure

# 2. 运行 100 万块全量基准（RSS + 1c/4c/8c/16c 吞吐/尾延迟 + 动态扩缩 ABA 压测）
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --instances 8 \
  --blocks-per-req 32 --http-threads 16 \
  --duration-sec 5 --concurrencies 1,4,8,16 --mode all
```

## 参考

- [`../../docs/research/tair-kvcache/overview.md`](../../docs/research/tair-kvcache/overview.md)（阿里 Tair KVCM 架构总览）
- [`../../docs/research/kvcm-vs-oss.md`](../../docs/research/kvcm-vs-oss.md)（KVCM 与开源方案对比）
- [`code-architecture.md`](code-architecture.md)（KVCM 控制面五层代码架构）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md)（管理面与控制面边界）
