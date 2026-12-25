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
| **KVCM 控制面**（`kvcm/kvcm/`） | 实例拓扑、任务台账、保活注册表 | 承接 Router 下发的实例级 intent；按各实例自身 TP 配置展开物理分片并调度 Mooncake copy/promote；完成后上报实例级 `READY` 或读 miss | 不做在线高并发前缀选路查询 |
| **Mooncake Master**（零修改） | 物理分片副本、segment、lease、全局副本计数 | 持有物理分片真值；最后一份副本移除时发布全局 `removed` 事件；提供零副作用 Admin `/batch_query_keys` 供低频抽查 | 不改源码、不承担前缀/路由语义 |

**关键结论：PD 分离不同 TP 配比共用同一张逻辑块表**
- 管理面索引只记录**逻辑块**（整段 `block_size` 个 token 对应的完整 KV 语义块），不感知 TP 切分。Prefill（如 TP=2/4）与 Decode（如 TP=8）只要模型权重版本、块长、哈希种子和 KV 数据类型一致，就共用同一个 `layout_id` 下的逻辑块表，直接互相复用前缀；物理分片映射与跨 TP 重排完全由控制面与传输层承接。
- 单实例读 miss 只清除该块的对应 `inst_id`（不动 `pool_state`），避免误伤其他实例的完整副本；只有收到 Mooncake Master 全局 `removed`（全池最后一份副本移除）或低频 Admin 抽查确认全池缺失时，才把 `pool_state` 置为 `Absent` 并清空实例槽。

---

## 2. 索引长什么样？（30 秒看懂三张表）

整个服务的核心数据结构非常简单——内存里只有**三张查找表**，没有前缀树，也不维护「实例 → 块」反向索引。一图总览三张表与 Router / 控制面 / Mooncake Master 的交互关系：

```mermaid
flowchart TB
    Router["Router / 管理面<br/>请求: K 个候选实例 + chunk_hash 序列"]
    CP["KVCM 控制面<br/>接实例级 Intent，按 TP 展开分片读写<br/>上报实例级 READY 与 读 Miss"]
    MC["Mooncake Master<br/>持有物理分片与全局副本真值<br/>上报全局 removed / 接受低频 Admin 抽查"]

    subgraph Index["管理面索引服务 (C++，无 TP 分片，无反向索引)"]
        direction TB
        subgraph Meta["两张极小辅助表 (共几 KB)"]
            T1["表1: InstanceDirectory<br/>外部名映射单调 u32 inst_id<br/>live_set + tombstone + 持久化高水位"]
            T2["表2: LayoutRegistry<br/>按 layout_id 隔离模型/块大小/哈希种子/精度<br/>路由至对应 ChunkTable（PD 异构 TP 共用）"]
        end

        subgraph Main["表3: ChunkTable (按 layout_id 分表，占 99.9% 内存)"]
            Shards["256 / 1024 个分段锁分桶<br/>shared_mutex + flat_hash_map + Clock 淘汰"]
            Key["Key (32 B)<br/>chunk_hash 链式块摘要"]
            RowHead["Value 行头 (16 B)<br/>pool_state(未知/无/有) · media(3FS)<br/>flags · len · referenced · deadline · revision"]
            Inline["内联模式 (16 B，覆盖 95%+ 普通块)<br/>行内直存 4 个 u32 inst_id<br/>零堆分配，Key + Value = 64 B"]
            Overflow["溢出模式 (极少数热点 System Prompt)<br/>16 B 原地变为 ptr + cap<br/>指向堆上有序 vector(u32)，缩回 4 以内释放"]
        end
    end

    Router -->|"1. 前缀查询 (P99 < 2ms)"| T1
    Router -->|"2. 选表"| T2
    T1 -.->|"翻译活跃 inst_id，O(1) 屏蔽死实例"| Shards
    T2 --> Shards
    Shards --> Key
    Key --> RowHead
    RowHead -->|"存活副本不超过 4"| Inline
    RowHead -->|"存活副本超过 4"| Overflow

    Router -->|"3. 下发实例级 Intent"| CP
    CP -->|"实例级 READY / 读 Miss 清位"| T1
    MC -->|"全局 removed 清 pool_state 与实例槽"| Shards
    CP <-->|"按实例 TP 展开物理分片键"| MC
```

```text
Router 请求 (layout_id, 候选实例列表, 逻辑块哈希序列)
     │
     ├──① 查表 1 InstanceDirectory：把候选实例名翻译成短整数 inst_id，并确认是否在线
     ├──② 查表 2 LayoutRegistry：   按 layout_id 找到该模型对应的独立块表
     └──③ 查表 3 ChunkTable：       按逻辑块哈希顺序点查「池里有没有 + 哪些 inst_id 本地有」
```

下面用一组真实样例数据直接展示这三张表分别存什么、怎么关联：

### 表 1：`InstanceDirectory`（实例名册：实例名 → 永不复用的短整数 `inst_id`）

把较长的字符串实例名映射成紧凑的 `uint32_t` 短整数编号（`1, 2, 3...`，`0` 表示空槽），同时记录当前哪些编号在线、哪些编号已退役。

| `instance_name` | `incarnation`（重启代次） | `inst_id` | 当前状态 | 说明 |
|---|---|---:|---|---|
| `prefill-0` | `pod-a1` | `1` | **在线（`live_set`）** | Prefill 实例（如 TP=4） |
| `decode-0` | `pod-b1` | `2` | **在线（`live_set`）** | Decode 实例（如 TP=8） |
| `decode-1` | `pod-c1` | `3` | **已下线（`tombstone`）** | 短期保留墓碑，拦截迟到的旧事件 |

> **为什么要这张表？** 表 3 存百万级块，每块只存 `[1, 2]` 这种 4 字节短整数而不是长字符串，极省内存；而且实例下线或原地重启只需改表 1（O(1)），完全不用立刻扫描表 3。

### 表 2：`LayoutRegistry`（模型命名空间路由：`layout_id` → 独立块表）

按 `(model_id, revision, block_size, hash_seed, kv_dtype)` 隔离不同模型或不同块划分，**不包含 TP**：

| `layout_id` | 配置摘要 | 指向的表 3 | 说明 |
|---|---|---|---|
| `qwen3-v1-b128-bf16` | `block_size=128, seed="vllm-none-hash"` | → `ChunkTable #A` | 该模型下所有 Prefill / Decode 实例（无论 TP 配比）共用 |
| `llama3-v1-b128-bf16` | `block_size=128, seed="0"` | → `ChunkTable #B` | 不同模型完全隔离，不串哈希 |

### 表 3：`ChunkTable`（核心块位置表，吃 99.9% 内存）

每个 `layout_id` 独享一张哈希表，以 32 字节逻辑块 SHA-256 摘要 `chunk_hash` 为键，记录「全池里有没有这块、二级介质在哪、哪些 `inst_id` 本地有完整副本」：

| Key：`chunk_hash`（32 B） | `pool_state`（全池状态） | `media`（二级介质） | `instances`（本地有副本的 `inst_id` 集合） | 业务含义 |
|---|---|---|---|---|
| `dc7cd136...`（块 0） | `2`（确认有） | `0` | `[1, 2]` | `prefill-0(1)` 与 `decode-0(2)` 本地都有 |
| `6a2573c8...`（块 1） | `2`（确认有） | `0` | `[1]` | 仅 `prefill-0(1)` 本地有；`decode-0(2)` 可从共享池拉取 |
| `eb4d29dc...`（块 2） | `1`（确认无） | `bit0 (disk/3FS)` | `[]` | DRAM 池已无副本，但 3FS 二级介质上有 |
| *未收录的块 3* | *无记录 → 视为 `0`（未知）* | `0` | `[]` | 索引未知该块 |

> **如何理解 `instances` 集合？** 绝大多数块同时只有 1–4 个实例有副本，所以行内直接内嵌 4 个 `uint32_t` 槽位（零堆分配）；只有热点公共前缀超过 4 个活副本时才自动溢出到堆数组，等副本退回 `<= 4` 又自动缩回行内并释放堆内存。

---

## 3. 一条请求的完整生命周期（端到端走查）

沿用上面三张表的样例数据，按时间线走一遍 4 个核心操作：

### 步骤 1：实例上线注册（`POST /instances/register`）
- `prefill-0`（TP=4，`incarnation="pod-a1"`）注册 → 表 1 分配 `inst_id=1`，加入 `live_set`。
- `decode-0`（TP=8，`incarnation="pod-b1"`）注册 → 表 1 分配 `inst_id=2`，加入 `live_set`。

### 步骤 2：逻辑块写入就绪（`POST /batch_mark_ready`）
- `prefill-0` 算完块 0、块 1 并写入共享池后，控制面整批上报 `layout_id="qwen3-v1-b128-bf16", instance="prefill-0", digests=[块0, 块1]`。
- 表 3 (`ChunkTable #A`) 将块 0、块 1 的 `pool_state` 置为 `确认有`，并写入 `inst_id=1`。
- 随后 `decode-0` 完成块 0 拉取并上报 `READY` → 表 3 块 0 更新为 `instances=[1, 2]`。

### 步骤 3：Router 前缀命中查询（`POST /query` 或 `POST /query_by_hash`）
假设新请求包含 3 块前缀 `[块0, 块1, 块2]`，Router 询问候选 `[prefill-0, decode-0]`（二者 TP 配比不同，但查同一张 `qwen3-v1-b128-bf16` 块表）：
1. **查表 1**：拿到 `prefill-0 → 1`（在线）、`decode-0 → 2`（在线）。
2. **查表 2**：路由到 `ChunkTable #A`。
3. **顺序点查表 3**：
   - **块 0**：`pool=确认有`，`1, 2` 均命中 → 两候选都本地命中；
   - **块 1**：`pool=确认有`，仅 `1` 命中 → `prefill-0` 本地命中，`decode-0` 标为 `remote`（可池内拉取）；
   - **块 2**：`pool=确认无, media=disk` → 两候选均标为 `media_only`。
4. **返回结果**（`block_size=128`，无任何 TP 分片字段）：
   - `pool_prefix_tokens = 256`（前 2 块在共享池内可拼齐）
   - `prefill-0`：`local_prefix_tokens = 256`，`fillable_prefix_tokens = 256`，`ranges = [{start:2, end:3, state:"media_only", media:1}]`
   - `decode-0`：`local_prefix_tokens = 128`，`fillable_prefix_tokens = 256`，`ranges = [{start:1, end:2, state:"remote", media:0}, {start:2, end:3, state:"media_only", media:1}]`

### 步骤 4：实例原地重启、滞后写拦截与后台慢回收（零反向索引如何自洽？）
假设 `decode-0` 故障并在原地以同名重启（新 `incarnation="pod-b2"`）：
1. **表 1 O(1) 切换（不扫表 3）**：表 1 给新 `decode-0` 分配全新 `inst_id=4`，把旧 `inst_id=2` 从 `live_set` 移除并放入 `tombstone`（默认保留 300 s）。
2. **读天然隔离（免疫 ABA）**：后续查询 `decode-0` 时，表 1 返回的是新编号 `4`。尽管表 3 块 0 里暂时还残留着 `[1, 2]`，但 `4 != 2` 且 `2` 已不在 `live_set`，新 `decode-0` 立刻看到 `local=0, remote=块0`，**绝不会误把重启前已丢失的本地缓存当成本地命中**。
3. **滞后写自动丢弃**：旧进程重启前发出的在途 `READY(inst_id=2)` 或 `unregister(incarnation="pod-b1")` 迟到时，因 `is_live(2)==false` / `incarnation` 不匹配而被直接忽略，不会污染新实例状态。
4. **死编号异步清理**：
   - **写时顺路清理**：下次有新实例向块 0 写 `READY` 时，顺手把已死的 `2` 覆盖掉；
   - **后台慢巡检 GC**：没有新写的冷块由后台线程按分桶低速轮转清扫，剔除 `2`、触发溢出回缩并回收过期空行。

---

## 4. 为什么不用前缀树？与业界开源实现对照

在「单请求按前缀链顺序点查 + 单块哈希事件独立更新/驱逐」的职责下，**平铺分桶哈希表**显著优于前缀树：
- 共享池允许任意中间块被独立驱逐，不能像引擎本地 Radix Tree 那样做断块级联删子树；
- 池事件只给单块摘要，不提供父哈希；若用前缀树，需在树外再挂一张全量哈希表造成 2–3× 内存开销，且热点公共前缀集中在根节点引发锁竞争。

与业界开源实现的显式对照（按 `docs/research/` 与上游源码核验）：

| 参考实现 | 代码符号锚点 | 直接借鉴点 | 关键差异与本设计取舍 |
|---|---|---|---|
| **阿里 Tair KVCM** | `src/master/meta/meta_local_backend.h::LocalLocationStore` / `MetaMemCacheItem`；`docs/design/meta_location_item_memory_compaction.md`；`docs/design/report_event_snapshot_uri_version.md`；`docs/design/event_report_background_gc.md` | 坚定采用平铺分桶哈希 + `std::shared_mutex`；内联槽 + 懒溢出堆分配并在回落后**主动释放降回内联**；明确**拒绝反向索引**，用读门控 + 后台周期 CAS 清扫；`HOST_DOWN` tombstone 防滞后事件复活 | Tair KVCM 是数据面物理元数据权威，必须存 `LocationSpec`（TP/PP）与物理 URI（320–400 B/key）；我们下沉物理分片给控制面与 Mooncake，单块仅 **32 B `ChunkRow`**（含 Key 共 **64 B**，实测净增 **88.5–90.4 B/块**） |
| **NVIDIA Dynamo FlashIndexer** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`；`lib/router/protocol/src/worker.rs::WorkerWithDpRank`；`lib/router/kv-indexer/src/registry.rs::IndexRegistry` | 路由索引彻底去 TP 分片；按 `CacheSemanticsId`（即 `layout_id`）分表隔离；小扇出内联 + 大扇出溢出 | Dynamo 默认 CRTC 前缀树依赖引擎连续事件流且需每 worker 反向表 `LaneLookup`；我们共享池独立驱逐 + 零反向索引，平铺分桶更干净 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 严格递增 `incarnation` + `_departed` tombstone 免疫原地重启 ABA | LMCache `KeyDirectory` 把 `kv_rank` 编进 `ObjectKey` 且维护 `_l1_keys_by_instance` 反向索引；我们去 rank 分片、无反向索引 |

---

## 5. 底层内存布局与并发实现细节

### 5.1 表 1 `InstanceDirectory`（`include/kvcm_index/instance_directory.h`）

- **COW 不可变快照 + `dir_id`/`epoch` 线程本地缓存（零跨 NUMA 自旋锁）**：
  - 每次注册/注销/清 tombstone 在写互斥锁内浅拷贝构建新 `Snapshot`，先 `std::atomic_store_explicit(&snapshot_, next, release)` 再递增 64 B 缓存行独立对齐的 `std::atomic<uint64_t> epoch_`。
  - 针对 GCC 12 libstdc++ 下 C++17 `std::atomic_load(std::shared_ptr*)` 底层使用全局 16 槽自旋锁 `_Sp_locker` 的问题，读/写热路径改走 `thread_local_snapshot()`：以 `(dir_id_, epoch_)` 为键缓存 `thread_local std::shared_ptr<const Snapshot>`；稳态热路径仅需一次共享只读缓存行上的 `epoch_.load(acquire)`（零 `_Sp_locker` 自旋锁、零 `shared_ptr` 控制块跨 NUMA 引用计数原子写）。
  - 单调递增永不复用的 `dir_id_` 彻底隔离多 `InstanceDirectory` 实例及析构后地址复用（ABA）场景；`thread_local` 仅持有自包含不可变 `Snapshot` 的 `shared_ptr`（无反向裸指针），线程退出时自动释放，ASan/LSan 零泄漏、TSan 零数据竞争。
- **滑窗位图 `is_live(inst_id)`**：在 `Snapshot` 构建时计算 `[min_live_id, max_live_id]`，跨度 `<= 1,048,576`（`<= 128 KiB`）时物化为紧凑 `std::vector<uint64_t>` 位图，热路径 `is_live()` 退化为两次整数比较 + 一次位测试（~1 ns）；超大跨度自动回退 `live_set` 哈希表。
- **高水位持久化**：配置 `--high-water-path` 后，每次分配新 `inst_id` 经 `.tmp` + `fsync` + `rename` 原子落盘 `next_inst_id` 与 `manager_epoch`，索引进程重启后续增，彻底杜绝反向 ABA。

### 5.2 表 3 `ChunkTable` 与 32 B `ChunkRow`（`include/kvcm_index/chunk_table.h`）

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

- **内联 / 溢出与自动回缩**：
  - **内联态（`len <= 4`）**：覆盖 95%+ 普通块，零堆分配。写时单趟扫描 4 槽顺路剔除死 `inst_id` 并就地覆写空槽；仅当 4 个已有槽全活且写入第 5 个活实例时才升级为堆上有序 `uint32_t[]`（初容量 8，倍增）。
  - **溢出态自动回缩**：写时顺路压实、`batch_invalidate_instance`、`batch_remove_pool` 或后台 GC 后，只要存活 `inst_id` 数 `<= 4`，立即把元素搬回 `inline_ids[4]` 并 `delete[]` 释放堆内存。
- **分桶 Clock 淘汰**：利用 `ankerl::unordered_dense::map::values()` 底层连续数组，零链表指针开销；每桶达到 `max_per_shard` 时沿 `clock_hand` 优先回收过期/无活副本的死行，再按二次机会（清 `referenced`）淘汰冷块。
- **后台两阶段 CAS 慢巡检 GC**：
  - **阶段 1（`shared_lock`）**：低速轮转每次扫小批（默认 `64` 行），仅记录脏行 `(digest, expected_revision)`；**干净分桶全程不拿写锁，零阻塞读流量**；
  - **阶段 2（`unique_lock`）**：仅对脏行复核 `row.revision == expected_revision` 并对照最新 `Snapshot` 清理死号/触发回缩/删死行；若期间并发新写改了 `revision`，CAS 自动跳过防误删。

### 5.3 并发安全三条底线

1. **分桶写锁内二次判活**：`batch_mark_ready` 在批量入口复用单份线程本地快照；拿到每个表 3 分桶 `unique_lock` 后做 1 ns 的 `dir.epoch() != snap_epoch` 检查，目录变化时立即刷新快照并二次校验 `is_live(inst_id)`，已下线直接放弃写入，防止滞后 `READY` 写脏刚被 `batch_remove_pool` 清掉的 `pool_state`。
2. **批量操作按分桶分组加锁**：所有批量写/删接口先在锁外按 `shard_id` 排序分组，再按升序分桶号逐桶加一次 `unique_lock` 批量完成，无死锁且极大摊薄锁开销。
3. **读路径零堆分配 + 原子 Clock 标记**：`probe_block` 在分桶 `shared_lock` 内复用栈缓冲直接输出各候选本地命中，并用 `check-before-store` 的 1 B `std::atomic<uint8_t>` 更新 `referenced`，通过 ThreadSanitizer 严格验证无数据竞争。

---

## 6. HTTP/1.1 JSON 接口契约

原生多线程 C++ HTTP 服务（`cpp-httplib` + `nlohmann/json`，强制开启 `TCP_NODELAY` 与 Keep-Alive，彻底消除 Nagle + Delayed ACK 尾延迟）。响应已**彻底移除 `slice_count` 与 TP 切片掩码**。所有接收 `incarnation`（含兼容别名 `generation`）与 `instance_name` / `instance_id` 字段的端点均执行**严格 JSON 字符串类型校验**：遇到非字符串且非 `null` 的 JSON 值（整型、布尔、数组、对象等）显式返回 HTTP `400` 及错误详情，不再静默折叠为空串。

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

## 7. 已实机核验的协议兼容性基线（保留自 Kunpeng 920 实测）

1. **vLLM 0.30.0 链式 SHA-256 键格式（已逐字节对齐）**：
   - `VllmChainHasher` 内置精确复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`SHORT_BINUNICODE`/`BINUNICODE`、`SHORT_BINBYTES`、`BININT1/BININT2/BININT/LONG1`、`EMPTY_TUPLE`/`TUPLE1..3`/`MARK..TUPLE`、`MEMOIZE`）与 OpenSSL `EVP_MD_CTX` SHA-256（x86_64 SHA-NI / Kunpeng 920 ARMv8 Crypto 硬件加速）。
   - **OpenSSL 3.0 Provider 锁优化**：在 `OPENSSL_VERSION_NUMBER >= 0x30000000L` 时通过进程级 RAII 单例缓存一次 `EVP_MD_fetch(nullptr, "SHA256", nullptr)`（退出时 `EVP_MD_free` 零泄漏；OpenSSL 1.1.x 自动回退 `EVP_sha256()`），消除 OpenSSL 3.0 下每块 `EVP_DigestInit_ex` 触发隐式 provider 查找锁的并发瓶颈。
   - 默认 `hash_seed="vllm-none-hash"`（对应未设 `PYTHONHASHSEED`），同时支持 `"0"`（对应 `PYTHONHASHSEED=0`）。
   - 对 `range(256)`、`B=128` 的两块摘要与上游 vLLM 0.30.0 实机值逐字节一致（纳入 CI 单元测试门禁）：
     - `seed="vllm-none-hash"`：`dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02`、`6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770`
     - `seed="0"`：`de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301`、`e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678`
2. **Mooncake `v0.3.13.post1` Admin 与事件兼容性（零修改 Mooncake）**：
   - Admin `GET /batch_query_keys`（零副作用、不续租、不触发 SSD 晋升）与 `GET /get_segments_detail` 字段全部兼容，可直接用于低频抽样对账写入 `POST /batch_apply_pool_status`。
   - 预编译 `mooncake_master` 若未开 ZMQ 发布器，装 `libzmq` 开发包并以 `-DENABLE_KV_EVENTS=ON` 重编即可，无需修改 Mooncake 源码。

---

## 8. 性能验证与 Kunpeng 920 实机压测记录

### 8.1 Kunpeng 920 (`aarch64`, 192 核 / 8 NUMA) 实机终态验证（对比旧 Python 基线）

在昇腾服务器纯 CPU 容器（HCE 3.0 `aarch64`，`g++ 12.3.1`，`cmake 4.4.4`，`OpenSSL 3.0.12`，`Release` 零警告编译，`ctest` **11/11 全通 0.47 s**）完成 100 万块（1,000,032 块 × 256 桶 × 8 候选 × 32 块/请求，32 HTTP 线程，全部 `Errs=0`）与真实 `vllm 0.30.0` / `vllm-ascend 0.30.0` 双种子逐字节对拍（`range(256)` 与 32 块 `range(4096)` 全部 100% 一致）：

| 指标 | 旧 Python 分片版（Kunpeng 920 单进程 / 8 进程） | 新 C++ 三表去分片版（Kunpeng 920 二轮终态，单进程） | 对比改善 |
|---|---|---|---|
| **100 万块建表耗时** | 97.8 s（1p）/ 113 s（8p） | **0.43 s**（全内联 `overflow=0`） | **快 227×** |
| **100 万块进程 RSS** | 555.7 MiB（547 B/块）；8 进程 **4.34 GiB** | **88.80 MiB 总计 / 86.20 MiB 净增（90.39 B/块）** | **单进程降 6.3×，较 8 进程省 49×** |
| **HTTP `/query_by_hash` (len)** | 8c: 1p 9.77 ms / 8p 4,568 QPS · 3.84 ms | **8c: 49,057 QPS · P99 0.202 ms**；**32c: 186,376 QPS · P99 0.211 ms** | 8c **10.7× QPS / 19× 降 P99**；1c→32c **27.9×** 近似线性扩展 |
| **HTTP `/query_by_hash` (ranges)** | 8c: 1p 21.46 ms / 8p **75.25 ms GC**（16c 114.4 ms） | **8c: 43,681 QPS · P99 0.224 ms**；**32c: 168,762 QPS · P99 0.225 ms** | 彻底消除 GC 尖刺，**P99 降 336×–515×** |
| **HTTP `/query` (4,096 tok)** | 8c: 8p 4,079 QPS · 4.51 ms (len) / 2,439 QPS · 7.79 ms (ranges) | **8c: 11,681–11,849 QPS · P99 0.727–0.736 ms**；**32c: 46,619–47,392 QPS · P99 0.734–0.743 ms** | 8c–32c P99 稳平 **0.73–0.75 ms**（不到 3 ms 预算的 1/4），1c→32c **31×** 线性扩展 |
| **HTTP `/batch_mark_ready (32)`（写）** | — | **8c: 61,717 req/s · P99 0.160 ms**；**32c: 242,526 req/s（776 万块/秒）· P99 0.166 ms** | 1c→32c **23.4×** 线性扩展，P99 稳压 0.17 ms |
| **动态扩缩 + ABA + GC 压测** | — | **641,707 查询** · 45,600 过期写拦截 · **0 ABA 违规** · 4,096 溢出块 100% 自动回缩内联 | 11 个 HTTP 端点、`incarnation` 400 校验与高水位落盘全通 |

### 8.2 Kunpeng 920 (`aarch64`, 8 NUMA) 三项优化修复前后实机对照

首轮 Kunpeng 920 实机验证定位出 3 项高并发与健壮性改进点，修复后（`0a7b42f` / `860c681`）经二轮纯 CPU 实机复测全部达成并超额兑现收益：

1. **修复 1（`InstanceDirectory::snapshot()` 8-NUMA 无锁 `dir_id`/`epoch` + `thread_local` 缓存 + 批量快照复用）**：彻底根除 GCC 12 libstdc++ `_Sp_locker` 跨 NUMA 自旋锁与引用计数争抢。
2. **修复 2（OpenSSL 3.0 `EVP_MD_fetch("SHA256")` 全局 RAII 缓存）**：彻底消除 OpenSSL 3.0 每块 `EVP_DigestInit_ex` 的隐式 provider lookup 锁。
3. **修复 3（HTTP `incarnation` 严格字符串类型校验）**：实启 `kvcm_index_server` 验证全部 7 类端点：传入 `1`、`true`、`{}`、`[1, 2]` 均显式返回 HTTP `400` `{"error":"incarnation must be a string"}`，合法字符串 `"inc-1"` 全部返回 `200`。

| 维度 & 工作负载 | 并发 | 首轮基线 (`9bd7966`) | 二轮复测 (`860c681`) | QPS 提升 / P99 改善 |
|---|---:|---|---|---|
| **100 万块净增 RSS / 填充** | — | 86.39 MiB（90.59 B/块）/ 0.43 s | **86.20 MiB（90.39 B/块）/ 0.43 s** | 零内存回归（总 RSS 88.80 MiB） |
| **进程内 `batch_mark_ready(32)`** | 1c / 4c / 8c | 103.0k / 50.4k / 50.1k req/s | **414.3k / 787.5k / 883.6k req/s** | **4.02× / 15.63× / 17.65×** |
| **进程内 `batch_mark_ready(32)`** | **16c** | 37,577 req/s · P99 0.716 ms | **1,704,048 req/s（5,453 万块/秒）· P99 0.025 ms** | **45.35× QPS，P99 降 28.6×** |
| **进程内 `batch_mark_ready(32)`** | **32c** | 22,910 req/s · P99 2.191 ms | **1,294,950 req/s · P99 0.075 ms** | **56.52× QPS，P99 降 29.2×** |
| **HTTP `/batch_mark_ready (32)`** | 8c | 47,167 req/s · P99 0.346 ms | **61,717 req/s · P99 0.160 ms** | **1.31× QPS，P99 降 2.16×** |
| **HTTP `/batch_mark_ready (32)`** | **16c** | 28,681 req/s · P99 0.907 ms | **122,105 req/s · P99 0.164 ms** | **4.26× QPS，P99 降 5.53×** |
| **HTTP `/batch_mark_ready (32)`** | **32c** | 22,338 req/s · P99 2.078 ms | **242,526 req/s（776 万块/秒）· P99 0.166 ms** | **10.86× QPS，P99 降 12.52×** |
| **进程内 `query_tokens` (len)** | 8c / 16c | 41.1k / 42.2k QPS · P99 0.277 / 0.756 ms | **97.8k / 197.3k QPS · P99 0.091 / 0.094 ms** | **2.38× / 4.68× QPS，P99 降 3.0–8.0×** |
| **进程内 `query_tokens` (len)** | **32c** | 38,140 QPS · P99 1.746 ms | **376,595 QPS · P99 0.099 ms** | **9.87× QPS，P99 降 17.64×** |
| **进程内 `query_tokens` (ranges)** | **32c** | 35,795 QPS · P99 1.832 ms | **371,830 QPS · P99 0.104 ms** | **10.39× QPS，P99 降 17.62×** |
| **HTTP `/query (len)` (4,096 tok)** | 8c / 16c / **32c** | 11.2k / 21.2k / 33.2k QPS · P99 0.83 / 0.89 / 1.36 ms | **11.8k / 23.7k / 47.4k QPS · P99 0.727 / 0.737 / 0.734 ms** | 32c **+42.9% QPS，P99 降 45.9%** |
| **HTTP `/query (ranges)` (4,096 tok)** | 8c / 16c / **32c** | 11.0k / 20.7k / 35.3k QPS · P99 0.82 / 0.89 / 1.26 ms | **11.7k / 23.4k / 46.6k QPS · P99 0.736 / 0.752 / 0.743 ms** | 32c **+32.0% QPS，P99 降 41.2%** |
| **进程内 `query_by_hash` (len/ranges)** | **32c** | 514.3k / 537.0k QPS | **660.2k / 777.9k QPS** | **+28.4% / +44.9% QPS** |
| **动态扩缩 + ABA churn 查询** | 4 读 + 1 写 | 387,473 查询 · `aba_violations=0` | **641,707 查询** · `aba_violations=0` · `overflow_chunks=0` | **+65.6% 吞吐**，零违规、100% 回缩 |

> 云端 4 vCPU x86_64 CI / 本地回归（Release / ASan+UBSan / TSan `ctest` 11/11 全通零泄漏零竞态）：100 万块净增 RSS **84.35 MiB（88.45 B/块）**，进程内 `query_tokens(4c)` **71.6k QPS**（+2.0×），`batch_mark_ready(32)` 16c **1.12M req/s**（HTTP 16c **57.6k req/s**，零回落）。

### 8.3 昇腾 Kunpeng 920 (`aarch64`) 编译与复测命令

三个 MIT 单头第三方依赖通过 `git submodule` 锁定在 `kvcm/cpp/index/third_party/`（无需拉取仓根 `3rdparty/` 大参考仓；无网 Kunpeng 机先在有网环境初始化这 3 个 submodule 后同步即可）：

```bash
# 1. 仅按路径浅初始化 3 个 C++ 第三方依赖 submodule
git submodule update --init --depth 1 \
  kvcm/cpp/index/third_party/unordered_dense \
  kvcm/cpp/index/third_party/cpp-httplib \
  kvcm/cpp/index/third_party/json

# 2. Release 编译并运行单元测试（11/11）
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/kvcm-index-release -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-release --output-on-failure

# 3. 运行 100 万块全量基准（RSS + 1c..32c 读写吞吐/尾延迟 + 动态扩缩 ABA 压测）
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --instances 8 \
  --blocks-per-req 32 --http-threads 32 \
  --duration-sec 4 --concurrencies 1,4,8,16,32 --mode all
```

## 参考

- [`../../docs/research/tair-kvcache/overview.md`](../../docs/research/tair-kvcache/overview.md)（阿里 Tair KVCM 架构总览）
- [`../../docs/research/kvcm-vs-oss.md`](../../docs/research/kvcm-vs-oss.md)（KVCM 与开源方案对比）
- [`code-architecture.md`](code-architecture.md)（KVCM 控制面五层代码架构）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md)（管理面与控制面边界）
