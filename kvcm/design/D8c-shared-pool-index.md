# D8c：共享池管理面 C++ 统一索引设计

> **代码位置**：`kvcm/cpp/index/`（C++20 实现）。
> **适配基线**：Mooncake `v0.3.13.post1`（零修改 Mooncake 源码）；数据结构参考阿里 Tair KVCM（`alibaba/tair-kvcache`）的分桶平铺哈希、小集合内联/大集合溢出及后台定时清理思路。

---

## 1. 职责边界

同一个前缀的 KV 块可能分布在多台实例的共享 DRAM 池或二级存储介质（3FS / 本地盘 / NoF）中。Router 选路与会话感知调度需要通过一次管理面查询回答两类问题：
1. **块可用性视图**：每个候选实例从头连续本地命中多少 token（`local_prefix_tokens`）、共享池内可拼齐多少 token（`pool_prefix_tokens`）、候选实例补拉后可达多少 token（`fillable_prefix_tokens`），以及按逻辑块聚合的缺失区间（`ranges`）。
2. **会话状态视图**：当请求携带 `session_id` 时，该会话当前处于哪个生命周期状态、最近一次执行的实例及其在线存活性、上下文版本、分支与前缀锚点（`frontier_hash`），以及滞留时长与复算收益提示（`eta_ms`、`reuse_prob`）。

系统按三层划分状态与职责：

| 层 | 持有状态 | 职责 | 边界 |
|---|---|---|---|
| **KVT 管理面统一索引**（本文，`kvcm/cpp/index/`） | 实例目录 + 布局映射 + 块状态表（逻辑块摘要 → 本地副本集合 / 全池状态 / 二级介质） + 同级独立会话表（`session_id` → 会话亲和与生命周期视图） | 作为路由与调度的统一状态索引视图，一次查询联合返回逻辑块命中与会话亲和快照；维护实例在线状态、重启隔离与后台周期清理；未来引擎负载、网络链路状态均以同级独立表扩展 | 按职责分表，逻辑块表不存 TP 分片数、物理 URI、segment 或 `session_id`；不承担任务编排与保活执行 |
| **KVCM 控制面**（`kvcm/kvcm/`） | 自身执行态：实例拓扑、任务台账（`tasks`）、保活注册表（`keepalive`） | 接收 Router 下发的实例级 intent，按各实例自身 TP 配置展开物理分片并调度 Mooncake copy/promote；维护块级保活租约；完成后上报实例级就绪或本地读失败 | 只管控制面自身执行态，与会话/块索引视图彻底解耦（`kvcm/kvcm/ledger.py` 中遗留的旧空 `sessions` 表将在后续单独清理） |
| **Mooncake Master** | 物理分片副本、segment、lease、全局副本计数 | 持有物理分片真值；全池最后一份副本移除时发布全局 `removed` 事件；提供零副作用 Admin `/batch_query_keys` 供低频抽查 | 零源码修改，不承担前缀、会话与路由语义 |

三条核心边界规则：
- **按逻辑块建索引，PD 异构 TP 共用同一块表**：块状态表以整段 `block_size` 个 token 对应的逻辑块哈希为键，只记录完整逻辑块在哪些实例或共享池中可用。Prefill（如 TP=2/4）与 Decode（如 TP=8）只要模型权重版本、块大小、哈希种子和 KV 数据类型一致，就共用同一个 `layout_id` 对应的块状态表，直接复用前缀；按实例 TP 展开物理分片键与跨 TP 重排由 KVCM 控制面和传输层完成。
- **失效粒度区分单台实例与整个共享池**：当某台推理实例去本地共享池读取某个逻辑 KV 块失败（该实例本地副本已被驱逐或不可用）时，控制面只通知索引移除这台实例对该逻辑块的本地副本记录，共享池整体可用状态及其他实例上已有的副本保持不变；只有当 Mooncake Master 确认整个共享池中该逻辑块的最后一份副本已被删除（通过全局 `removed` 事件或低频 Admin 抽查确认）时，索引才将该逻辑块标记为全池缺失，并清空所有实例的本地副本记录。
- **会话状态与块状态同级分表、零耦合**：多条会话共享同一段公共前缀（如系统提示词或共享代码库），将 `session_id` 塞入块行会破坏共享语义并膨胀块表内存。本服务在 `IndexEngine` 内建立与 `ChunkTable` 同级的独立 `SessionTable`，保持 `ChunkRow` 严格固定 32 B（100 万块约 `90 B/块`），同时支持在 `/query` 与 `/query_by_hash` 中按需 O(1) 联合返回会话亲和与状态快照，满足 [`D8-joint-scheduling.md`](D8-joint-scheduling.md) 与 L0/L1 联合调度需求。

---

## 2. 索引结构总览

索引服务对外仅暴露统一的 HTTP/1.1 接口，外部调用方（Router、KVCM 控制面、对账任务）只通过接口传参交互，不感知服务内部的表划分。服务内部在内存中维护四张同级结构：**实例目录**（`InstanceDirectory`）、**布局映射**（`IndexEngine::layouts_`）、**块状态表**（`ChunkTable`）与**会话状态表**（`SessionTable`），并由后台 GC 线程周期回收已下线实例编号、过期块行、过期会话与过期墓碑；块状态表采用分桶平铺哈希表，不构建前缀树，也不维护「实例 → 块」反向索引（选型论证见 §4）。

```mermaid
flowchart TB
    Router["Router (L0/L1)<br/>调用统一 HTTP 查询与会话接口<br/>入参: layout_id, 候选实例列表, 块哈希/token, 可选 session_id"]
    CP["KVCM 控制面<br/>按实例 TP 展开分片读写<br/>上报就绪与单实例失效"]
    MC["Mooncake Master<br/>持有物理分片真值<br/>发布全局 removed / 提供 Admin 抽查"]

    subgraph Index["KVT 管理面统一索引服务 (kvcm/cpp/index)"]
        direction TB
        API["HTTP/1.1 API 与 IndexEngine 统一入口<br/>对外屏蔽内部四张同级表"]

        subgraph Meta["目录与路由元数据 (共几 KB)"]
            T1["表 1：实例目录 InstanceDirectory<br/>by_name · live_bitmap/live_set · tombstones<br/>持久化高水位 next_inst_id"]
            T2["表 2：布局映射 IndexEngine::layouts_<br/>layout_id → ChunkTable"]
        end

        subgraph PeerTables["核心同级数据表 (各自分桶锁，零互侵)"]
            T3["表 3：块状态表 ChunkTable (按 layout_id 建表)<br/>256 分桶 shared_mutex + flat_hash_map + Clock<br/>Key: 32 B chunk_hash → Value: 32 B ChunkRow"]
            T4["表 4：会话状态表 SessionTable (同级独立表)<br/>64 分桶 shared_mutex + flat_hash_map + Clock<br/>Key: session_id → Value: SessionRecord (TTL + 亲和 + 状态)"]
        end

        GC["后台 GC 线程<br/>读锁扫描，仅对脏桶加写锁清理"]
    end

    Router -->|"1. HTTP 前缀/联合查询 & 会话更新"| API
    CP -->|"HTTP 写入就绪 / 单实例失效"| API
    MC -->|"全局 removed / 抽查对账"| API

    API -->|"① 实例名翻译与在线判活"| T1
    API -->|"② 按 layout_id 定位目标块表"| T2
    API -->|"③ 逻辑块顺序点查或批量更新"| T3
    API -->|"④ 可选 session_id O(1) 联合查询 / CRUD"| T4
    T2 -.->|"路由到对应 ChunkTable"| T3
    T1 -.->|"读时 O(1) 判活，屏蔽已下线编号"| T3
    T1 -.->|"O(1) 校验 last_inst_id 存活性"| T4

    GC -->|"剔除死编号 / 溢出回缩 / 删过期空行"| T3
    GC -->|"清理过期会话条目"| T4
    GC -->|"清理过期墓碑"| T1

    Router -->|"2. 下发实例级 Intent"| CP
    CP <-->|"按实例 TP 展开物理分片键"| MC
```

```text
Router HTTP 请求 (layout_id, 候选实例列表, 逻辑块哈希/token 序列, 可选 session_id)
  │
  ▼  IndexEngine 内部处理步骤（外部调用方无感知）
  ├──① 查布局映射 IndexEngine::layouts_：按 layout_id 定位模型对应的块状态表
  ├──② 查实例目录 InstanceDirectory：   将候选实例名翻译为短整数 inst_id 并校验在线状态
  ├──③ 查块状态表 ChunkTable：          按逻辑块哈希顺序点查全池状态与各 inst_id 命中情况
  └──④ 查会话状态表 SessionTable：      若传入 session_id，O(1) 获取会话快照并校验 last_inst_id 存活性
```

下面逐表给出四张同级结构的 Key / Value 组成、枚举口径与样例记录。

### 表 1：实例目录（`InstanceDirectory`）

推理实例在 K8s 中发生故障后常以同一 `instance_name` 原地重启，重启后该实例原有的本地内存缓存已全部丢失。为区分同名实例的旧进程与新进程，每次进程启动分配一个唯一的运行标识 **`incarnation`（重启代次）**（例如 Pod UID 或启动 UUID，如 `pod-b1`、`pod-b2`）。实例目录为每次有效注册分配单调递增、永不复用的 `uint32_t` 短整数编号 `inst_id`（`0` 表示空槽），内部维护三份结构：

```text
表 1：InstanceDirectory（C++20 atomic<shared_ptr<const Snapshot>>，写锁内深拷贝发布 + 高水位持久化）
│
├── (1) by_name（在线实例名映射表，透明 string_view 查找）
│     Key: instance_name (string)   ──►  Value: { inst_id: uint32, incarnation: string }
│     "prefill-0"                   ──►  { inst_id: 1, incarnation: "pod-a1" }
│     "decode-0"                    ──►  { inst_id: 2, incarnation: "pod-b1" }
│
├── (2) live_bitmap / live_set（在线编号集合，供 O(1) is_live(inst_id) 判活）
│     Key: inst_id (uint32)         ──►  Value: 是否在线 (1 bit / set 成员)
│     { 1, 2 }  (编号跨度 <= 1,048,576 时物化为位图，超大跨度回退哈希集合)
│
└── (3) tombstones（已退役实例短期墓碑表，默认保留 300 s，由后台 GC 过期清理）
      Key: inst_id (uint32)         ──►  Value: { instance_name, incarnation, expire_sec }
      inst_id = 3                   ──►  { "decode-1", "pod-c1", expire_sec = T + 300 }
```

- `by_name` 只存当前在线实例；实例注销或同名称换代后，旧记录立即从 `by_name` 和 `live_bitmap/live_set` 移除，并写入 `tombstones` 短期保留，用于在保留窗口内拦截旧进程的迟到写请求或陈旧重注册。
- 块状态表与会话表统一引用 4 字节短整数 `inst_id`；实例下线或原地重启只需修改实例目录（O(1)），既能立即屏蔽块表里的旧副本，也能令会话表中的 `last_instance_live` 瞬时翻转为 `false`。

### 表 2：布局映射（`IndexEngine::layouts_`）

由 `IndexEngine` 在服务内部按 `(model_id, revision, block_size, hash_seed, kv_dtype)` 划分命名空间并路由到各自的块状态表（与 TP 配比无关），外部调用方只需在请求中传递 `layout_id`：

```text
表 2：IndexEngine::layouts_（透明 string_view 查找映射）
  Key: layout_id (string)     ──►  Value: { LayoutConfig, shared_ptr<ChunkTable> }
  "qwen3-v1-b128-bf16"        ──►  { block_size=128, seed="vllm-none-hash", table → ChunkTable #A }
  "llama3-v1-b128-bf16"       ──►  { block_size=128, seed="0",              table → ChunkTable #B }
```

该模型下所有 Prefill / Decode 实例（无论 TP 配比）共用 `ChunkTable #A`；不同模型权重版本或哈希种子使用独立 `ChunkTable`。

### 表 3：块状态表（`ChunkTable`）

每个 `layout_id` 独享一张分桶哈希表，占块索引主体内存。表内状态字段统一采用数字枚举编码：

**`PoolState`（全池可用状态，`uint8_t` 枚举）**：

| 枚举值 | 常量名 | 含义 |
|---:|---|---|
| `0` | `kUnknown` | 未收录或未知状态 |
| `1` | `kAbsent` | 确认共享 DRAM 池无可用副本 |
| `2` | `kPresent` | 确认共享 DRAM 池有可用副本 |

**`MediaMask`（二级存储介质，`uint8_t` 数字位掩码枚举，可按位或组合，取值 `0..7`）**：

| 枚举值 | 常量名 | 含义 |
|---:|---|---|
| `0` | `kMediaNone` | 无二级介质副本记录 |
| `1` | `kMediaDisk` | 3FS / 共享磁盘（`1 << 0`） |
| `2` | `kMediaLocalDisk` | 本机本地盘（`1 << 1`） |
| `4` | `kMediaNof` | NoF 存储（`1 << 2`） |
| 组合值（如 `5`） | `kMediaDisk \| kMediaNof` | 同时存在于多种二级介质时按位或叠加 |

`ChunkTable` 的 Key / Value 内存结构如下（`static_assert(sizeof(ChunkRow) == 32)` 且 `sizeof(std::pair<Digest32, ChunkRow>) == 64`）：

```text
表 3：ChunkTable（每个 layout_id 独立建表，默认 256 个分桶，每桶独立 shared_mutex）
  Shard[0..255]: flat_hash_map<Digest32, ChunkRow>
  ┌─────────────────────────────┬──────────────────────────────────────────────────────────┐
  │ Key: chunk_hash (32 B)      │ Value: ChunkRow (固定 32 B，Key + Value = 64 B / 1 缓存行) │
  │ 逻辑块链式 SHA-256 摘要     │  ├─ pool_state (4 bit): PoolState 枚举 (0 / 1 / 2)       │
  │  - 前 8 B: 桶内哈希         │  ├─ media (uint8):      MediaMask 枚举 (0..7)            │
  │  - 次 8 B: 分桶路由         │  ├─ deadline_sec (4 B): TTL 到期单调秒 (0=永不过期)       │
  │                             │  ├─ revision / ref:     清理版本号 (1 B) + Clock 位 (1 B) │
  │                             │  ├─ inline_ids[4] (16B):行内直存最多 4 个 uint32 inst_id │
  │                             │  └─ overflow (8 B ptr): 活副本 > 4 时指向堆有序 vector   │
  └─────────────────────────────┴──────────────────────────────────────────────────────────┘
```

样例记录（对应 `ChunkTable #A`）：

| Key：`chunk_hash`（32 B） | `pool_state`（`PoolState`） | `media`（`MediaMask`） | `instances`（本地有副本的 `inst_id` 集合） | 业务含义 |
|---|---:|---:|---|---|
| `dc7cd136...`（块 0） | `2` | `0` | `[1, 2]` | `prefill-0(1)` 与 `decode-0(2)` 本地都有 |
| `6a2573c8...`（块 1） | `2` | `0` | `[1]` | 仅 `prefill-0(1)` 本地有；`decode-0(2)` 可从共享池拉取 |
| `eb4d29dc...`（块 2） | `1` | `1` | `[]` | DRAM 池已无副本，3FS（`media=1`）上有副本 |
| *未收录的块 3* | `0`（隐式） | `0` | `[]` | 索引未知该块 |

### 表 4：会话状态表（`SessionTable`）

与 `ChunkTable` 同级的独立分桶哈希表，承接 [`D8-joint-scheduling.md`](D8-joint-scheduling.md) 与 L0/L1 会话亲和、分支上下文及生命周期视图。状态字段采用与 `PoolState` / `MediaMask` 一致的数字枚举口径：

**`SessionState`（会话生命周期状态，`uint8_t` 枚举，与 D8 §5.2 7 态逐项对应）**：

| 枚举值 | 常量名 | 含义 |
|---:|---|---|
| `0` | `kObserving` | 观察期（首轮或尚未满足驻留门槛） |
| `1` | `kActive` | 活跃推理中 |
| `2` | `kPaused` | 轮间停顿（工具调用 / 等待用户输入） |
| `3` | `kRetained` | 明确保留（已固定驻留或预保留前缀） |
| `4` | `kReleasing` | 正在释放或降层中 |
| `5` | `kClosed` | 已结束（Clock 淘汰时优先回收） |
| `6` | `kMigrating` | 迁移中（节点下线触发搬迁，完成后回切活跃） |

`SessionTable` 的 Key / Value 内存结构如下：

```text
表 4：SessionTable（默认 64 个分桶，每桶独立 shared_mutex，透明 string_view 查找，默认上限 100,000 条）
  Shard[0..63]: flat_hash_map<string, Entry>
  ┌─────────────────────────────┬──────────────────────────────────────────────────────────┐
  │ Key: session_id (<= 256 B)  │ Value: Entry { SessionRecord + 1 B atomic ClockRef }     │
  │                             │  ├─ branch_id (<=128B) / layout_id (<=256B)              │
  │                             │  ├─ last_instance_name (<=256B) + last_inst_id (uint32)  │
  │                             │  ├─ context_version (uint32)                             │
  │                             │  ├─ state (uint8): SessionState 枚举 (0..6)              │
  │                             │  ├─ eta_ms (uint32) + reuse_prob (float [0.0, 1.0])      │
  │                             │  ├─ ttl_sec / expires_at_sec / updated_at_sec (uint32)   │
  │                             │  ├─ frontier_hash (32 B) + has_frontier (bool)           │
  │                             │  └─ prefix_hashes (vector<Digest32>, <= 4096 块)         │
  └─────────────────────────────┴──────────────────────────────────────────────────────────┘
```

样例记录：

| Key：`session_id` | `branch_id` | `layout_id` | `last_instance_name` / `last_inst_id` | `state` | `eta_ms` / `reuse_prob` | `frontier_hash` | 业务含义 |
|---|---|---|---|---:|---|---|---|
| `"agent-sess-42"` | `"tool-1"` | `"qwen3-v1-b128-bf16"` | `"decode-0"` / `2` | `2` (`kPaused`) | `250` / `0.90` | `6a2573c8...` | 工具调用停顿，倾向复用到 `decode-0(2)` |
| `"chat-sess-99"` | `"main"` | `"qwen3-v1-b128-bf16"` | `"prefill-0"` / `1` | `1` (`kActive`) | `0` / `0.75` | `dc7cd136...` | 活跃会话，在线实例 `1` 有效 |

- **零拷贝热路径视图**：`/query` 与 `/query_by_hash` 调用 `SessionTable::get_view` 获取轻量 `SessionView`，仅读取 `frontier_hash` 与 `prefix_len`，不拷贝 `prefix_hashes` 向量，并借助同一份线程本地 `InstanceDirectory::Snapshot` O(1) 计算 `last_instance_live`。
- **TTL 与容量防护**：未传 `ttl_sec` 时使用默认 TTL（`--session-ttl`，默认 `3600 s`）；显式传入 `ttl_sec = 0` 视为立即失效并删除已有条目、不留存新条目（杜绝泄漏）；达到分桶容量上限（`--max-sessions`，默认 `100,000`）时按 Clock 淘汰，优先回收已过期或 `kClosed(5)` 条目；后台 GC 线程按分桶读锁扫描并在有过期条目时加写锁清理。

---

## 3. 核心操作流程

沿用上面的样例数据，按时间顺序走查 5 个操作：

### 步骤 1：实例上线注册（`POST /instances/register`）
- `prefill-0`（TP=4，`incarnation="pod-a1"`）注册，实例目录分配 `inst_id=1`，写入 `by_name` 与 `live_bitmap/live_set`。
- `decode-0`（TP=8，`incarnation="pod-b1"`）注册，实例目录分配 `inst_id=2`，写入 `by_name` 与 `live_bitmap/live_set`。

### 步骤 2：逻辑块写入就绪（`POST /batch_mark_ready`）
- `prefill-0` 算完块 0、块 1 并写入共享池后，控制面批量上报 `layout_id="qwen3-v1-b128-bf16", instance="prefill-0", digests=[块0, 块1]`。
- `ChunkTable #A` 将块 0、块 1 的 `pool_state` 置为 `2`（`kPresent`），并写入 `inst_id=1`。
- `decode-0` 完成块 0 拉取并上报 `READY` 后，块 0 更新为 `instances=[1, 2]`。

### 步骤 3：会话状态写入与更新（`POST /sessions/upsert`）
- Router L1 上报 `session_id="agent-sess-42", branch_id="tool-1", layout_id="qwen3-v1-b128-bf16", last_instance_name="decode-0", state=2, eta_ms=250, reuse_prob=0.9, prefix_hashes=[块0, 块1]`。
- `IndexEngine` 从 `InstanceDirectory` 自动解析 `decode-0 → inst_id=2`，将 `frontier_hash` 缺省设为 `prefix_hashes.back()`（块 1），写入 `SessionTable` 并返回 `last_instance_live=true`。

### 步骤 4：Router 前缀与会话联合查询（`POST /query` 或 `POST /query_by_hash`）
新请求包含 3 块前缀 `[块0, 块1, 块2]` 并附带 `session_id="agent-sess-42"`，Router 调用统一查询接口传入 `layout_id="qwen3-v1-b128-bf16"` 与候选 `[prefill-0, decode-0]`；`IndexEngine` 在服务内部依次执行：
1. **查布局映射**：按 `layout_id` 定位到 `ChunkTable #A`。
2. **查实例目录**：从 `by_name` 查得 `prefill-0 → 1`（在线）、`decode-0 → 2`（在线）。
3. **顺序点查块状态表**：
   - **块 0**：`pool_state=2`，`1, 2` 均命中，两候选本地命中；
   - **块 1**：`pool_state=2`，仅 `1` 命中，`prefill-0` 本地命中，`decode-0` 标为 `remote`；
   - **块 2**：`pool_state=1, media=1`，两候选均标为 `media_only`。
4. **O(1) 查会话状态表**：读取 `agent-sess-42` 的轻量 `SessionView`（`state=2`, `last_inst_id=2`, `last_instance_live=true`, `frontier_hash=块1`, `prefix_len=2`）。若请求未传 `session_id`，跳过此步且响应中不输出 `session` 字段，保持完全向后兼容。
5. **返回结果**（`block_size=128`）：
   - `pool_prefix_tokens = 256`
   - `prefill-0`：`local_prefix_tokens = 256`，`fillable_prefix_tokens = 256`，`ranges = [{start:2, end:3, state:"media_only", media:1}]`
   - `decode-0`：`local_prefix_tokens = 128`，`fillable_prefix_tokens = 256`，`ranges = [{start:1, end:2, state:"remote", media:0}, {start:2, end:3, state:"media_only", media:1}]`
   - `session`：`{session_id:"agent-sess-42", found:true, state:2, last_instance_name:"decode-0", last_inst_id:2, last_instance_live:true, frontier_hash:"6a2573c8...", prefix_len:2, ...}`

### 步骤 5：实例原地重启、迟到事件拦截与后台清理
假设 `decode-0` 故障后原地以同名重启（新启动代次 `incarnation="pod-b2"`）：
1. **实例目录 O(1) 切换**：给新 `decode-0` 分配全新 `inst_id=4` 并更新 `by_name` 与 `live_bitmap/live_set`，将旧 `inst_id=2` 移出在线集合并写入 `tombstones`（默认保留 300 s）。
2. **块表与会话表同步隔离（防止 ABA）**：
   - 块表查询拿到新编号 `4`，旧编号 `2` 已下线，新 `decode-0` 立即看到 `local=0, remote=块0`，不会误判重启前缓存命中；
   - 会话表 `agent-sess-42` 仍记录旧 `last_inst_id=2`，联合查询与 `/sessions/get` 通过 `is_live(2)==false` 立即返回 `last_instance_live=false`，提示 Router 放弃失效亲和。
3. **拦截迟到写与重注册**：旧进程重启前发出的在途 `READY(inst_id=2)` 或 `unregister(incarnation="pod-b1")` 因 `is_live(2)==false` 或 `incarnation` 不匹配被直接忽略；在墓碑保留期内到达的迟到 `register(decode-0, "pod-b1")` 由 `tombstones` 拒绝。
4. **异步回收**：
   - **写时顺路覆盖**：下次有新实例向块 0 写 `READY` 时，顺手覆盖已下线的 `2`；
   - **后台轮转清理**：后台 GC 线程按分桶低速轮转清扫 `ChunkTable`（剔除死编号、溢出回缩、删除过期空行）、`SessionTable`（清理过期会话）与 `InstanceDirectory`（清理到期墓碑）。

---

## 4. 数据结构选型与开源参考

### 4.1 关键技术选型论证

1. **采用分桶平铺哈希表，不构建前缀树（Radix Tree）**：
   - **中间块独立驱逐**：Mooncake 共享池按块级租约与容量淘汰，任意中间块都可能先于后缀块被单独驱逐，不满足前缀树「中间节点失效即可级联删整棵子树」的前提。
   - **事件载荷与内存放大**：全局 `removed` 事件只携带单块哈希，不含父块哈希。若维护前缀树，需额外挂一张覆盖全量块哈希的辅助映射（`chunk_hash → tree_node`）才能 O(1) 定位节点，带来约 2–3× 内存开销（节点指针、子表与反向映射），同时树节点删边会引入根节点与路径锁竞争。
   - **与前缀查询天然契合**：每次请求查询已按前缀顺序生成链式块哈希序列 `[B0, B1, ..., Bn]`，对 256 分桶平铺哈希逐块 O(1) 点查并在首次池 miss 时早停（仅长度模式），即可完整表达连续前缀命中语义，同时将 100 万块总内存控制在约 `90 B/块` 并保持高并发读扩展性。
2. **采用逻辑编号门控 + 异步清理，不维护「实例 → 块」反向索引**：
   - **内存与写放大**：维护每台实例持有的全部块清单会为每份副本额外增加一条反向边（约 40–80 B/副本），且每次 `READY` 写入或单块淘汰都要争抢该实例对应的反向表写锁。
   - **实例故障/重启需 O(1) 瞬时隔离**：单台实例可关联数十万至上百万块；若实例宕机或原地重启时依赖反向索引遍历删块，既会在清理期间持续占用写锁导致查询尾延迟毛刺，又会在遍历未完成前暴露重启前的旧副本。
   - **O(1) 判活替代同步扫描**：通过单调递增且永不复用的 `inst_id` 将实例生命周期状态收敛到几 KB 的 `InstanceDirectory`，实例重启时 O(1) 换号立即在块表与会话表读路径屏蔽全部旧副本，死编号留待后续写覆盖与后台分桶 GC 低速回收。
3. **`SessionTable` 独立同级建表，严守 32 B `ChunkRow` 零膨胀**：
   - 块表（百万至千万级）按内容哈希寻址，会话表（万至十万级）按 `session_id` 寻址，二者生命周期与基数相差两个数量级；同级分表既保证 `ChunkRow` 固定 32 B、一条缓存行容纳一个 `Key + Value`（64 B），又允许单次 HTTP 查询复用同一线程本地实例快照 O(1) 联合读取块命中与会话亲和。

### 4.2 相关开源项目对照

与相关开源项目的对照（详见 `docs/research/`）：

| 参考项目 | 源码符号 | 借鉴点 | 差异 |
|---|---|---|---|
| **阿里 Tair KVCM** | `kv_cache_manager/meta/meta_local_backend.h::MetaLocalBackend`、`meta_indexer.h::MetaIndexer` | 分桶平铺哈希 + `std::shared_mutex`；小集合内联、大集合溢出堆分配并在回落后主动释放回缩；无反向索引，靠读门控 + 后台周期清理；`HOST_DOWN` 墓碑拦截迟到事件 | Tair KVCM 持有数据面物理元数据（含 `LocationSpec` 与物理 URI，每键约 320–400 B）；本服务只存逻辑块状态，每行 `ChunkRow` 固定 32 B（含 32 B Key 共 64 B），并将 `SessionTable` 作为同级独立表维护 |
| **NVIDIA Dynamo FlashIndexer** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`、`registry.rs::IndexRegistry` | 路由索引只存逻辑块，按 `CacheSemanticsId`（对应 `layout_id`）分表隔离；小扇出内联 + 大扇出溢出 | Dynamo 默认前缀树依赖引擎连续事件流并维护每 worker 反向表；本服务面向共享池独立驱逐，采用分桶平铺哈希且无反向索引 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 严格递增 `incarnation` 与 `_departed` 墓碑，防止同名实例原地重启产生 ABA | LMCache `KeyDirectory` 将 `kv_rank` 编入 `ObjectKey` 并维护按实例的反向索引；本服务不记录 rank 分片，无反向索引 |
| **vLLM Q3 KV/Session 路线** | `docs/research/vllm/kv-session-roadmap.md`（`session_id` / `continuation_id` / retention） | 以 `session_id` 承载多轮连续性、分支与保留提示，与块级内容寻址解耦 | vLLM 在引擎侧按实例局部维护会话提示；本服务在管理面统一索引内以同级 `SessionTable` 汇聚全局会话亲和与在线实例存活性，供 Router 跨节点决策 |

---

## 5. 内存布局与并发设计

### 5.1 实例目录（`include/kvcm_index/instance_directory.h`）

- **不可变快照与线程本地缓存**：注册、注销或清理墓碑时，在写互斥锁内深拷贝构造新 `Snapshot`，通过 C++20 `std::atomic<std::shared_ptr<const Snapshot>>`（`memory_order_release`）发布，并递增独立 64 B 缓存行对齐的 `epoch_`。内部热路径通过 `(dir_id_, epoch_)` 线程本地缓存复用 `std::shared_ptr<const Snapshot>`，外部通过 `with_snapshot` 作用域回调或 `snapshot()` 持有安全副本；稳态查询只需一次 `epoch_.load(acquire)`，无跨核锁竞争与引用计数争抢。`by_name` 支持透明 `std::string_view` 查找，热路径不分配 `std::string`。
- **墓碑保留与退役拦截**：实例注销或同名称换代时记录退役 `(inst_id, instance_name, incarnation, expire_sec)`；在 `tombstone_ttl_sec` 窗口内拒绝同 `(instance_name, incarnation)` 的迟到重注册；配置 `--tombstone-ttl 0` 时不写入墓碑；后台 GC 周期调用 `prune_expired_tombstones` 回收过期墓碑。
- **滑窗位图 `is_live(inst_id)`**：构建 `Snapshot` 时计算在线编号区间 `[min_live_id, max_live_id]`，跨度 `<= 1,048,576`（`<= 128 KiB`）时物化为 `std::vector<uint64_t>` 位图，热路径判活只需两次整数比较与一次位测试；超大跨度自动回退 `live_set` 哈希表。
- **高水位持久化**：配置 `--high-water-path` 后，每次分配新 `inst_id` 通过 `.tmp` + `fsync` + `fclose` 检查 + `rename` + 父目录 `fsync` 原子落盘 `next_inst_id` 与 `manager_epoch`；启动加载时仅在文件不存在（`ENOENT`）时从 `1` 初始化，遇到权限/I/O 错误或格式损坏直接拒绝启动。

### 5.2 块状态表与 32 B `ChunkRow`（`include/kvcm_index/chunk_table.h`）

- **分桶平铺哈希**：默认 `256` 桶（支持 `[1, 65536]` 内任意 2 的幂），每桶配备 64 B 缓存行对齐的 `std::shared_mutex` 与 `ankerl::unordered_dense::map<Digest32, ChunkRow, Digest32Hash>`。
- **免二次散列**：`Digest32` 为 SHA-256 摘要，前 8 B 通过 `using is_avalanching = void;` 直接作为 `unordered_dense` 桶内哈希，次 8 B（偏移 `8..15`）用于分桶路由，两个 64 位字统计独立。
- **32 B `ChunkRow`（`Key 32 B + Value 32 B = 64 B`，占 1 条缓存行）**：

```text
Offset  Size  Field           Semantics
0      16 B   inline_ids[4]   内联槽位：行内直存最多 4 个 uint32_t inst_id（无堆分配）
16      8 B   overflow        std::unique_ptr<std::vector<uint32_t>>（活副本 > 4 时托管堆上有序集合；<= 4 时为空）
24      4 B   deadline_sec    单调秒级 TTL（0 = 永不过期，>=1 = 到期单调秒，64 位饱和加法防回绕）
28      1 B   revision        内部修订号（写/失效/移除递增，用于后台清理版本校验）
29      1 B   state_len       低 4 位 inline_len (0..4)，高 4 位 pool_state (0=Unknown, 1=Absent, 2=Present)
30      1 B   media           MediaMask 枚举值（0=None, 1=Disk/3FS, 2=LocalDisk, 4=NoF，按位或 0..7）
31      1 B   referenced      1 B mutable 原子 Clock 访问标记（读路径无竞争置位）
```

- **内联与溢出自动回缩**：
  - **内联态（`overflow == nullptr`，`inline_len <= 4`）**：写操作单趟扫描 4 槽，顺路剔除已下线 `inst_id` 并就地覆写空槽；仅当 4 个已有槽全在线且写入第 5 个在线实例时分配 `std::unique_ptr<std::vector<uint32_t>>`（初预留 8 槽，按升序维护）。
  - **溢出回缩**：写时顺路压实、`batch_invalidate_instance`、`batch_remove_pool` 或后台清理后，存活 `inst_id` 数量 `<= 4` 时将元素搬回 `inline_ids[4]` 并调用 `overflow.reset()` 释放堆容器。
- **分桶 Clock 淘汰与负缓存保护**：基于 `ankerl::unordered_dense::map::values()` 连续数组实现，无额外链表指针开销；分桶达到 `max_per_shard` 时沿 `clock_hand` 优先回收过期或无活副本且无有效负缓存的行，再按二次机会（清 `referenced`）淘汰冷块。未过期的 `kAbsent` 负缓存行（`deadline_sec > now_sec`）受保护，到期后再由淘汰或后台清理回收。

### 5.3 会话状态表（`include/kvcm_index/session_table.h`）

- **分桶锁与透明查找**：默认 `64` 桶（支持 `[1, 4096]` 内任意 2 的幂），每桶 64 B 对齐的 `std::shared_mutex` + `ankerl::unordered_dense::map<std::string, Entry, StringViewHash, std::equal_to<>>`；`get` / `get_view` / `erase` 全程透明 `std::string_view` 查找，热读路径零 `std::string` 堆分配。
- **硬容量与输入防护**：强制校验字段长度上限（`session_id <= 256`、`branch_id <= 128`、`layout_id <= 256`、`last_instance_name <= 256`、`prefix_hashes <= 4096`）、枚举范围（`state ∈ [0, 6]`）与浮点合法性（`reuse_prob ∈ [0.0, 1.0]` 且有限值）；每桶硬上限 `max_per_shard = ceil(max_sessions / num_shards)`，满载时执行 Clock 淘汰（优先回收过期或 `kClosed` 会话），防止 DoS 或 OOM。
- **TTL、`ttl_sec=0` 零泄漏与原子游标无写锁 GC**：写操作按 64 位饱和加法计算 `expires_at_sec`（覆写已逻辑过期但尚未被 GC 物理移除的槽位时返回 `created=true`）；显式传 `ttl_sec=0` 直接删除已有会话且不写入新条目；读操作惰性过滤过期条目；每桶 `gc_cursor` 与 `gc_sweeps` 均采用 `std::atomic`，后台 GC 线程在 `shared_lock` 下完成扫描与游标推进，干净分桶全程零写锁（避免高并发读下尾部过期会话饥饿），仅对存在过期条目的脏桶加 `unique_lock` 复核后删除，且即使尚未注册任何 `layout_id` 也能持续回收。

### 5.4 并发控制要点

1. **分桶写锁内二次判活**：`batch_mark_ready` 在批量入口复用单份线程本地快照；拿到每个块状态表分桶 `unique_lock` 后检查 `dir.epoch() != snap_epoch`，目录变化时刷新快照并复核 `is_live(inst_id)`，已下线实例直接放弃写入。
2. **批量操作按分桶排序加锁**：所有批量写/删接口在锁外按 `shard_id` 排序分组，按分桶号升序逐桶加一次 `unique_lock` 完成批量更新，防止死锁并摊薄锁开销。
3. **读路径栈缓冲与原子访问位**：`ChunkTable::probe_block` 在分桶 `shared_lock` 内复用栈缓冲输出各候选本地命中，`ChunkTable` 与 `SessionTable` 均采用 1 B `ClockRef`（`std::atomic<uint8_t>`）标记访问位，通过 ThreadSanitizer 验证零数据竞争。

---

## 6. HTTP/1.1 JSON 接口

服务基于 `cpp-httplib` 与 `nlohmann/json` 实现多线程 HTTP/1.1 接口，启用 `TCP_NODELAY`、Keep-Alive、请求体上限（默认 `16 MiB`）与线程池队列上限（默认 `4096`）。所有接口严格校验 JSON 字段类型、字符串长度与数值范围（包括 `incarnation`/`generation`、`instance_name`/`instance_id`、`ttl_sec`、`media <= 7`、`state ∈ [0, 6]`、`reuse_prob ∈ [0.0, 1.0]`、`num_shards ∈ [1, 65536]` 且为 2 的幂、`max_chunks >= 0`）。参数与 JSON 格式错误返回 HTTP `400`，目标会话不存在或已过期返回 HTTP `404`，服务端 I/O 或内部异常返回 HTTP `500`。

| 分类 | 端点 | 核心入参 | 核心响应 |
|---|---|---|---|
| **查询** | `POST /query` | `decision_id?, layout_id, session_id?, candidates[{instance_name, incarnation?}], include_ranges?, token_ids[]` | `decision_id, layout_id, directory_epoch, block_size, pool_prefix_tokens, candidates[...]`；传入 `session_id` 时附加 `session` 快照对象（未传时省略，完全向后兼容） |
| **查询** | `POST /query_by_hash` | 同上，将 `token_ids` 换为 64-hex `seq_hashes[]` | 同上 |
| **写入** | `POST /batch_mark_ready` | `layout_id, instance_name/inst_id, incarnation?, digests[], media?, ttl_sec?` | `applied, skipped_dead, inst_id, directory_epoch` |
| **对账** | `POST /batch_apply_pool_status` | `layout_id, items[{digest, pool_state, media?, ttl_sec?}]` | `applied` |
| **单实例失效** | `POST /batch_invalidate_instance` | `layout_id, instance_name/inst_id, incarnation?, digests[]` | `updated, not_found`（只清该 `inst_id`，保留 `pool_state`） |
| **全池移除** | `POST /batch_remove_pool` | `layout_id, digests[], ttl_sec?` | `removed, not_found`（置 `pool_state=absent`、清全实例槽、递增 `revision`） |
| **会话写入** | `POST /sessions/upsert` | **整行覆盖（PUT 语义）**：`session_id, branch_id?, layout_id?, last_instance_name?, last_inst_id?, context_version?, state?, eta_ms?, reuse_prob?, ttl_sec?, frontier_hash?, prefix_hashes?`（未传可选字段重置为默认值；同时传 `last_instance_name` 与非零 `last_inst_id` 时校验目录映射一致性，错配返回 `400`） | `session_id, stored, created, expired_immediately, last_inst_id, last_instance_live, expires_at_sec, updated_at_sec, directory_epoch`（覆写已逻辑过期槽位时 `created=true`） |
| **会话查询** | `POST /sessions/get` | `session_id` | 命中返回 `200` 及完整 `SessionRecord`、`last_instance_live`、`directory_epoch`；不存在或已过期返回 `404` |
| **会话删除** | `POST /sessions/delete` | `session_id` | 成功返回 `200 {session_id, deleted:true}`；不存在或已过期返回 `404` |
| **实例注册** | `POST /instances/register` | `instance_name, incarnation` | `instance_name, incarnation, inst_id, replaced_inst_id, directory_epoch, reused_existing` |
| **实例注销** | `POST /instances/unregister` | `instance_name, incarnation?` | `unregistered, inst_id, directory_epoch` |
| **布局注册** | `POST /layouts/register` | `layout_id, model_id?, block_size?, hash_seed?, num_shards?, max_chunks?` | 规范化后的布局配置 |
| **运维** | `GET /healthz` / `GET /stats` | — | 健康状态 / 块统计、在线实例数、墓碑数、活跃会话数与会话淘汰/GC 计数、进程 RSS |

**`ranges` 状态枚举、联合查询语义与不变量**：
- 本地命中块不写入 `ranges`；其余块按连续相同 `(state, media)` 合并为半开区间 `[start, end)`，其中 `state ∈ {"remote", "media_only", "missing", "unknown"}`，`media` 为 `MediaMask` 数字枚举（`0..7`）。
- 仅长度模式（`include_ranges=false`）在首次池 miss 时早停；`/query` 在该模式下按 `8 → 16 → 32 → ... → 512` 块倍增批算 SHA-256，减少无效哈希计算。
- `/query` 与 `/query_by_hash` 传入 `session_id` 时：命中返回 `session.found=true` 及完整轻量快照（含 `last_instance_live`、`state`、`frontier_hash`、`prefix_len`）；未命中或已过期仍返回 HTTP `200`（附带块命中结果）且 `session={session_id, found:false}`。
- 响应满足 `0 <= local_prefix_tokens <= fillable_prefix_tokens <= pool_prefix_tokens <= num_full_blocks * block_size`。

---

## 7. 协议兼容基线

1. **vLLM 0.30.0 链式 SHA-256 哈希**：
   - `VllmChainHasher` 复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`SHORT_BINUNICODE`/`BINUNICODE(0x58)` 及 `>= 64 KiB` 独立字符串省略 `FRAME` 规则、`SHORT_BINBYTES`、`BININT1/BININT2/BININT/LONG1`、`EMPTY_TUPLE`/`TUPLE1..3`/`MARK..TUPLE`、`MEMOIZE`），结合 OpenSSL `EVP_MD_CTX` SHA-256（支持 x86_64 SHA-NI 与 aarch64 ARMv8 Crypto 硬件指令）；当前支持纯文本块（三元组 `(parent, tuple(chunk), extra_keys)` 中 `extra_keys` 固定为 `None`，不含多模态或 LoRA 附加键）。
   - 在 OpenSSL 3.0+ 环境下通过进程级 RAII 单例缓存 `EVP_MD_fetch(nullptr, "SHA256", nullptr)`（退出时 `EVP_MD_free` 释放；OpenSSL 1.1.x 回退 `EVP_sha256()`），避免高频哈希路径重复查询 provider。
   - 默认 `hash_seed="vllm-none-hash"`（对应未设 `PYTHONHASHSEED`），同时支持 `"0"`（对应 `PYTHONHASHSEED=0`）。
   - 对 `range(256)`、`block_size=128` 的两块摘要与 vLLM 0.30.0 / vllm-ascend 0.30.0 逐字节一致（已纳入单元测试门禁）：
     - `seed="vllm-none-hash"`：`dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02`、`6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770`
     - `seed="0"`：`de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301`、`e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678`
2. **Mooncake `v0.3.13.post1` 兼容**：
   - Admin `GET /batch_query_keys`（零副作用、不续租、不触发 SSD 晋升）与 `GET /get_segments_detail` 字段完整兼容，可供低频抽样对账写入 `POST /batch_apply_pool_status`。
   - 若预编译 `mooncake_master` 未开启 ZMQ 发布器，安装 `libzmq` 开发包并以 `-DENABLE_KV_EVENTS=ON` 重编即可启用，无需修改 Mooncake 源码。

---

## 8. 实测性能与构建方式

### 8.1 Kunpeng 920 (`aarch64`) 纯 CPU 实机全量实测

测试环境：昇腾服务器纯 CPU 容器（Kunpeng 920 5250，192 核 / 8 NUMA，HCE 3.0 `aarch64`，`g++ 12.3.1`，OpenSSL `3.0.12`，Release C++20 `-Wall -Wextra -Wpedantic -Werror` 构建；实测基于提交 `b085ad2`）。`ctest` 13/13 通过（`0.74 s`）；真实 `vllm v0.30.0` 纯 CPU 哈希链对拍（默认 seed、`"0"`、`len=300`、`len=70000`）7/7 逐字节一致。

**一、`ChunkTable` 100 万块基准**（1,000,032 块 × 256 分桶 × 8 候选实例 × 32 块/请求 / 4,096 token，32 HTTP 线程，`Errs = 0`）：

| 指标 | 测试条件 | 实测结果（Kunpeng 920） |
|---|---|---|
| **100 万块建表耗时** | 单进程，全内联（`overflow=0`） | `0.45 s` |
| **100 万块进程内存（RSS）** | 单进程总计 / 净增（`sizeof(ChunkRow) == 32 B`） | `88.89 MiB` 总计 / `86.34–86.47 MiB` 净增（`90.53–90.67 B/块`） |
| **进程内 `query_by_hash` (len / ranges)** | 16c / 32c，32 块/请求 | 16c `763.5k` / `679.8k QPS`（P99 `0.036` / `0.038 ms`）；32c `668.1k` / `626.8k QPS`（P99 `0.110` / `0.122 ms`） |
| **进程内 `query_tokens` (len / ranges)** | 32 并发，4,096 token | `380.5k` / `391.6k QPS`，P99 `0.100` / `0.097 ms` |
| **进程内 `batch_mark_ready (32)`** | 16 并发 / 32 并发 | `1,657.2k req/s`（P99 `0.027 ms`）/ `1,566.5k req/s`（5,013 万块/秒，P99 `0.072 ms`） |
| **HTTP `POST /query_by_hash` (len)** | 8 并发 / 32 并发 | `49,958 QPS`（P99 `0.184 ms`）/ `192,025 QPS`（P99 `0.201 ms`） |
| **HTTP `POST /query_by_hash` (ranges)** | 8 并发 / 32 并发 | `44,577 QPS`（P99 `0.213 ms`）/ `175,104 QPS`（P99 `0.219 ms`） |
| **HTTP `POST /query` (len / ranges, 4,096 tok)** | 8 并发 / 32 并发 | 8c `11,914` / `11,635 QPS`（P99 `0.724` / `0.742 ms`）；32c `47,115` / `46,396 QPS`（P99 `0.738` / `0.751 ms`） |
| **HTTP `POST /batch_mark_ready (32)`** | 8 并发 / 32 并发 | `63,237 req/s`（P99 `0.167 ms`）/ `234,382 req/s`（750 万块/秒，P99 `0.176 ms`） |
| **动态扩缩 + 重启 ABA + 后台清理压测** | `--mode churn` | `542,809` 次查询，`45,600` 次过期写拦截，`0` ABA 违规，`4,096` 溢出块 100% 自动回缩内联 |

**二、`SessionTable` 10 万活跃会话基准**（独立 `--mode session` 进程，100,000 会话 × 64 分桶，32 HTTP 线程，`Errs = 0`）：

| 指标 | 测试条件 | 实测结果（Kunpeng 920） |
|---|---|---|
| **10 万会话建表耗时与 RSS** | 64 分桶，`active_sessions=100,000` | `0.09 s`，净增 RSS `30.24 MiB`（`317.11 B/会话`） |
| **进程内 `session_get`** | 16 并发 / 32 并发 | `8.90M QPS`（P99 `0.001 ms`）/ `7.45M QPS`（P99 `0.003 ms`） |
| **进程内 `session_upsert` (更新)** | 16 并发 / 32 并发 | `9.48M QPS`（P99 `0.006 ms`）/ `8.87M QPS`（P99 `0.011 ms`） |
| **进程内 `query_by_hash+session` (32 块)** | 16 并发 / 32 并发 | `754.0k QPS`（P99 `0.035 ms`）/ `647.0k QPS`（P99 `0.110 ms`） |
| **HTTP `POST /sessions/get`** | 8 并发 / 32 并发 | `114,498 QPS`（P99 `0.079 ms`）/ `438,315 QPS`（P99 `0.100 ms`） |
| **HTTP `POST /sessions/upsert`** | 8 并发 / 32 并发 | `107,286 QPS`（P99 `0.101 ms`）/ `411,029 QPS`（P99 `0.107 ms`） |
| **HTTP `POST /query_by_hash+session` (32 块)** | 8 并发 / 32 并发 | `45,504 QPS`（P99 `0.193 ms`）/ `172,445 QPS`（P99 `0.227 ms`） |

### 8.2 x86_64 CI 环境与 Sanitizer 验证（4 vCPU，`g++ 13.3.0`，C++20）

- Release、ASan+UBSan、TSan 三套 `-std=c++20 -Wall -Wextra -Wpedantic -Werror` 构建 0 告警，`ctest` 13/13 全通（零泄漏、零 UB、零数据竞争）。
- 100 万块净增 RSS 为 `84.52 MiB`（`88.63 B/块`）；10 万活跃会话净增 RSS 为 `28.66 MiB`（`300.48 B/会话`）。

### 8.3 构建与压测

第三方单头依赖通过 `git submodule` 锁定在 `kvcm/cpp/index/third_party/`，完整依赖表与 sanitizer 构建命令见 [`../cpp/index/README.md`](../cpp/index/README.md)：

```bash
# 1. 按路径浅初始化 3 个 C++ 第三方依赖 submodule
git submodule update --init --depth 1 \
  kvcm/cpp/index/third_party/unordered_dense \
  kvcm/cpp/index/third_party/cpp-httplib \
  kvcm/cpp/index/third_party/json

# 2. Release 构建并运行单元测试
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/kvcm-index-release -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-release --output-on-failure

# 3. 运行 100 万块 + 10 万会话全量基准测试
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --sessions 100000 --session-shards 64 \
  --instances 8 --blocks-per-req 32 --http-threads 32 \
  --duration-sec 4 --concurrencies 1,4,8,16,32 --mode all
```

## 参考

- [`../../docs/research/tair-kvcache/overview.md`](../../docs/research/tair-kvcache/overview.md)（阿里 Tair KVCM 架构总览）
- [`../../docs/research/kvcm-vs-oss.md`](../../docs/research/kvcm-vs-oss.md)（KVCM 与开源方案对比）
- [`../../docs/research/vllm/kv-session-roadmap.md`](../../docs/research/vllm/kv-session-roadmap.md)（vLLM 会话连续性与保留路线）
- [`code-architecture.md`](code-architecture.md)（KVCM 控制面五层代码架构）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md) / [`D9-kv-services.md`](D9-kv-services.md)（管理面与控制面边界）
