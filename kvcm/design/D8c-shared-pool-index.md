# D8c：共享池管理面 C++ 统一索引设计

> **代码位置**：`kvcm/cpp/index/`（C++20 实现）。
> **适配基线**：Mooncake `v0.3.13.post1`（零修改 Mooncake 源码）；块表结构参考阿里 Tair KVCM（`alibaba/tair-kvcache`）的分桶平铺哈希、小集合内联与大集合溢出思路，会话亲和与块级引用计数投影参考 SGLang `#29173`、vLLM `#48501`/`#51428` 与本仓 [`D8-joint-scheduling.md`](D8-joint-scheduling.md)。

---

## 1. 职责边界

同一个前缀的 KV 块可能分布在多台推理实例的共享 DRAM 池或二级存储介质（3FS / 本地盘 / NoF）中。Router 选路、D8 L0/L1/L2 会话主动生命周期调度与池侧缓存治理需要通过管理面索引回答三类问题：
1. **块可用性视图**：每个候选实例从头连续本地命中多少 token（`local_prefix_tokens`）、共享池内可拼齐多少 token（`pool_prefix_tokens`）、候选实例补拉后可达多少 token（`fillable_prefix_tokens`），以及按逻辑块聚合的缺失区间（`ranges`）。
2. **会话亲和与主动生命周期视图**：当请求携带 `session_id` 时，该会话当前所处的 7 态生命周期状态（`state`）、最近一次执行的实例及其在线存活性、前缀长度（`prefix_len`），以及供 D8 L1/L2 决策消费的停顿预估（`eta_ms`）与复算收益提示（`reuse_prob`）。
3. **块级活跃引用计数与可回收提示（Hint）**：在发生上下文压缩（`compact`）、会话结束、容量淘汰或 TTL 到期时，精确计算哪些逻辑块的活跃会话引用计数归零（`zero_ref_hashes`），将其作为**可回收提示（Hint）**释放活跃会话保护，交由控制面结合公共前缀保护（如无 `session_id` 流量复用的公共 System Prompt）或共享池淘汰策略决定是否触发 Mooncake 主动删除，防止误删其他活跃会话或公共前缀块。

系统按三层划分状态与职责：

| 层 | 持有状态 | 职责 | 边界 |
|---|---|---|---|
| **KVT 管理面统一索引**（本文，`kvcm/cpp/index/`） | 实例目录 + 模型规格映射 + 块状态表（逻辑块哈希值 → 本地副本集合 / 全池状态 / 二级介质） + 会话状态表（`session_id` → 亲和、D8 主动生命周期信号与前缀列表） + 块引用计数表（`(model_spec, chunk_hash)` → 活跃引用计数与有界零引用提示队列） | 作为路由、L0/L1/L2 调度与缓存治理的统一状态索引视图，一次查询联合返回逻辑块命中与会话快照；维护实例在线状态、重启隔离、精确引用计数与后台周期清理；未来引擎负载、网络链路状态均以同级独立表扩展 | 按职责分表，逻辑块表只记录完整逻辑块状态，不存 TP/DP 分片数、物理 URI、segment 或会话信息；不承担物理搬迁编排、保活执行与最终删池裁决 |
| **KVCM 控制面**（`kvcm/kvcm/`） | 自身执行态：实例拓扑、任务台账（`tasks`）、保活注册表（`keepalive`） | 接收 Router 下发的实例级 intent，按各实例自身 TP 配置展开物理分片并调度 Mooncake copy/promote；维护块级保活租约；消费零引用可回收提示队列并结合公共前缀策略执行池侧删除或降层；上报实例级就绪状态 | 只管控制面自身执行态，与会话/块索引视图彻底解耦 |
| **Mooncake Master** | 物理分片副本、segment、lease、全局副本计数 | 持有物理分片真值；全池最后一份副本移除时发布全局 `removed` 事件；提供零副作用 Admin `/batch_query_keys` 供低频抽查 | 零源码修改，不承担前缀、会话与路由语义 |

四条核心边界规则：
- **按逻辑块建索引，PD 异构 TP 共用同一模型规格块表**：块状态表以整段 `block_size` 个 token 对应的逻辑块哈希值为键，只记录完整逻辑块在哪些实例或共享池中可用。`model_spec` 是逻辑模型命名空间键（与 TP/DP 物理分片解耦），`block_size`、`kv_dtype`、`hash_seed` 作为该命名空间的注册属性保存。Prefill（如 TP=2/4）与 Decode（如 TP=8）只要模型规格一致，就共用同一个 `model_spec` 对应的块状态表直接复用前缀；按实例 TP 展开物理分片键与跨 TP 重排由 KVCM 控制面和传输层完成。
- **失效粒度区分全池移除与单实例预留接口**：当 Mooncake Master 确认整个共享池中该逻辑块的最后一份副本已被删除（通过全局 `removed` 事件或低频 Admin 抽查确认）时，索引将该逻辑块标记为全池缺失，并清空所有实例的本地副本记录；同时索引保留单实例本地失效接口 `POST /batch_invalidate_instance`（**目标态预留接口**：当前 KVCM 控制面尚未接通单实例读池失败上报通路，现状依赖全池 `removed` 事件、低频对账与 TTL 兜底），未来接通后可只移除故障实例的本地副本记录而保留全池及其他实例副本。
- **会话状态与块状态同级分表、零耦合**：多条会话共享同一段公共前缀（如系统提示词或共享代码库），将 `session_id` 或引用计数塞入块行会破坏共享语义并膨胀百万级块表内存。本服务在 `IndexEngine` 内将 `SessionTable` 与 `BlockRefTable` 均作为与 `ChunkTable` 同级的独立分桶表维护，严守 `ChunkRow` 固定 32 B（100 万块净增内存约 85–90 MiB），未被引用的冷块在 `BlockRefTable` 中零额外内存占用。
- **单键 `session_id` + `merge_prefix` 兜底并行分叉 + `zero_ref` 可回收 Hint**：`SessionTable` 采用纯单键 `session_id` 建模（独立子会话天然分配独立 `session_id`）；当上游存在同 `session_id` 并行分叉回写场景时，写入方传入 `merge_prefix=true` 增量并入新块哈希值（仅新增 `+1`，绝不扣减旧分叉块引用），默认 `merge_prefix=false` 则执行精确集合 diff 覆盖（适配常规追加与 `compact` 重写）。`BlockRefTable` 产出的 `zero_ref` 事件定义为**可回收提示（Hint）**，仅代表活跃会话引用归零、解除会话级保护，是否物理删除由控制面叠加公共前缀保护或容量策略裁决。

---

## 2. 索引结构总览

索引服务对外暴露统一的 HTTP/1.1 JSON 接口，外部调用方（Router、KVCM 控制面、对账与回收任务）只需按接口协议交互，不感知服务内部的表划分。服务内部在内存中维护五张同级结构：**实例目录**、**模型规格映射**、**块状态表**、**会话状态表**与**块引用计数表**，并由后台清理线程周期回收已下线实例编号、过期块行、过期会话及到期黑名单；块状态表采用分桶平铺哈希表，不构建前缀树，也不维护「实例 → 块」反向索引（选型论证见 §4）。

```mermaid
flowchart TB
    Router["Router / D8 调度器（L0 选路 · L1/L2 生命周期）"]
    CP["KVCM 控制面（分片执行 · Hint 治理回收）"]
    MC["Mooncake Master（共享池物理真值）"]

    subgraph Index["KVT 管理面统一索引服务"]
        direction TB
        API["统一 HTTP/1.1 查询与管理入口"]

        subgraph Meta["目录与命名空间元数据"]
            T1["实例目录<br/>在线实例映射 · 存活判活 · 下线黑名单"]
            T2["模型规格映射<br/>逻辑模型命名空间 → 目标块表"]
        end

        subgraph PeerTables["核心同级数据表（物理隔离、独立分桶）"]
            T3["块状态表<br/>逻辑块哈希值 → 全池状态 · 介质 · 副本集合"]
            T4["会话状态表<br/>session_id → 亲和 · 7 态/eta/reuse · 前缀列表"]
            T5["块引用计数表<br/>(模型规格, 块哈希值) → 活跃引用数 · 零引用 Hint 队列"]
        end

        GC["后台周期清理线程"]
    end

    Router -->|"联合查询 / 会话更新 (compact 或 merge_prefix)"| API
    CP -->|"就绪上报 / 消费零引用 Hint / 预留单实例失效"| API
    MC -->|"全池 removed 事件 / 低频抽查对账"| API

    API -->|"实例名解析与在线校验"| T1
    API -->|"按模型规格定位块表"| T2
    API -->|"前缀点查与批量状态更新"| T3
    API -->|"单键会话读写与零拷贝快照查询"| T4
    API -->|"块引用查询与零引用 Hint 消费"| T5

    T2 -.->|"路由到对应块表"| T3
    T1 -.->|"读时判活，隔离已重启实例"| T3
    T1 -.->|"实时校验上次执行实例是否在线"| T4
    T4 -->|"覆盖 diff / merge_prefix 并集 / 删清同步增减引用"| T5

    GC -->|"剔除下线编号与过期空行"| T3
    GC -->|"清理过期会话并产出零引用 Hint"| T4
    GC -->|"清理过期下线黑名单"| T1

    Router -->|"下发实例级执行意图"| CP
    CP <-->|"按实例 TP 读写与策略性删除物理分片"| MC
```

下面逐表给出五张同级结构的字段定义、枚举口径与样例记录。

### 表 1：实例目录（`InstanceDirectory`）

推理进程发生故障后常以同一 `instance_name` 原地重启，重启后该进程原有的本地内存缓存已全部丢失。为区分同名实例的旧进程与新进程，每次推理进程启动分配一个唯一的运行标识 **`incarnation`（运行代次）**（如进程启动 UUID `run-b1`、`run-b2`）。实例目录为每次有效注册分配单调递增、永不复用的 4 字节短整数编号 `inst_id`（`0` 表示空槽）。

**关键机制说明**：
- **过期墓碑（下线实例短期黑名单）**：当某台推理实例注销或同名换代重启后，旧进程对应的编号会立即移出在线集合，并记入一份短期黑名单（即墓碑表，默认保留 300 秒）。在黑名单有效期内，旧进程重启前在途发出的迟到写请求、注销请求，或同地址旧运行代次的迟到重注册都会被直接拦截，避免旧进程脏数据污染新进程状态；超过保留期后由后台清理线程自动移除。
- **只读快照无锁读与高水位持久化**：实例上线下线属于低频变更，每次目录变更时在写锁内复制出一份新的只读快照并原子替换，读路径（每秒数十万次查询）全程无锁读取当前快照；同时把已分配的最大实例编号持久化到本地高水位文件，防止索引服务自身重启后重新从 `1` 分配编号而与历史残留编号发生撞号。

| 子结构 | Key | Value | 作用与样例 |
|---|---|---|---|
| 在线实例名映射 | `instance_name`（字符串） | `inst_id`（`uint32_t`）、`incarnation`（字符串） | `"prefill-0" -> {1, "run-a1"}`、`"decode-0" -> {2, "run-b1"}`；支持零拷贝 `string_view` 查找 |
| 在线编号集合 | `inst_id`（`uint32_t`） | 是否在线（1 bit 位图或哈希集合） | 编号跨度不超过 `1,048,576` 时物化为滑窗位图，读路径 O(1) 判活，超大跨度回退哈希集合 |
| 过期墓碑（下线黑名单） | `inst_id`（`uint32_t`） | `instance_name`、`incarnation`、`expire_sec`（到期单调秒） | 短期拦截已下线旧进程的迟到写请求与旧代次重注册，到期由后台清理回收 |

### 表 2：模型规格映射（`IndexEngine::models_`）

`model_spec` 是逻辑模型命名空间键（不涉及 TP/DP 物理分片），由调用方在注册或查询时传递。同一模型权重版本下，所有 Prefill / Decode 实例无论 TP 配比如何均共用该 `model_spec` 对应的块状态表；`block_size`、`kv_dtype`、`hash_seed` 等配置作为注册属性保存在 Value 中，重复注册相同配置具备幂等性，属性冲突返回 HTTP `400`。

| Key：`model_spec` | 属性 Value：`model_id` | 属性 Value：`kv_dtype` | 属性 Value：`block_size` | 属性 Value：`hash_seed` | 路由目标 |
|---|---|---|---:|---|---|
| `"qwen3-v1-b128-bf16"` | `"qwen3-32b"` | `"bf16"` | `128` | `"vllm-none-hash"` | `ChunkTable #A` |
| `"llama3-v1-b128-fp8"` | `"llama3-70b"` | `"fp8"` | `128` | `"0"` | `ChunkTable #B` |

### 表 3：块状态表（`ChunkTable`）

每个 `model_spec` 独享一张分桶平铺哈希表（默认 256 个分桶，每桶独立读写锁），占块索引主体内存。表内状态字段统一采用数字枚举编码：

**`PoolState`（全池可用状态，`uint8_t` 枚举）**：

| 枚举值 | 常量名 | 含义 |
|---:|---|---|
| `0` | `kUnknown` | 未收录或未知状态 |
| `1` | `kAbsent` | 确认共享 DRAM 池无可用副本 |
| `2` | `kPresent` | 确认共享 DRAM 池有可用副本 |

**`MediaMask`（二级存储介质，`uint8_t` 位掩码枚举，可按位或组合，取值 `0..7`）**：

| 枚举值 | 常量名 | 含义 |
|---:|---|---|
| `0` | `kMediaNone` | 无二级介质副本记录 |
| `1` | `kMediaDisk` | 3FS / 共享磁盘（`1 << 0`） |
| `2` | `kMediaLocalDisk` | 本机本地盘（`1 << 1`） |
| `4` | `kMediaNof` | NoF 存储（`1 << 2`） |
| 组合值（如 `5`） | `kMediaDisk \| kMediaNof` | 同时存在于多种二级介质时按位或叠加 |

**Key / Value 精确内存布局**（编译期断言 `sizeof(ChunkRow) == 32` 且 `sizeof(std::pair<Digest32, ChunkRow>) == 64`，一对 `Key + Value` 恰好占满 1 条 64 B CPU 缓存行）：

| 区域 | 字节偏移 | 字节宽 | 字段名与 C++ 类型 | 用途与对齐说明 |
|---|---:|---:|---|---|
| **Key（32 B）** | `0..31` | `32 B` | `Digest32`（`std::array<uint8_t, 32>`） | 逻辑块链式 SHA-256 哈希值：前 8 字节作桶内免二次散列哈希，次 8 字节（偏移 `8..15`）作分桶路由 |
| **Value（32 B `ChunkRow`）** | `0..15` | `16 B` | `inline_ids[4]`（`uint32_t[4]`） | 行内内联副本槽位，直接存放最多 4 个活跃实例的 `inst_id`，绝大多数块（单/双副本）全程零堆分配 |
| | `16..23` | `8 B` | `overflow`（`std::unique_ptr<std::vector<uint32_t>>`） | 溢出指针：当单块在线副本数超过 4 时，在堆上按升序存放全部在线 `inst_id`；副本数回落到 `<= 4` 时搬回 `inline_ids` 并立即释放堆内存 |
| | `24..27` | `4 B` | `deadline_sec`（`uint32_t`） | **4 字节无符号整数单调秒级 TTL**（可覆盖约 136 年，绝非 4 bit）：`0` 表示永不过期，`>= 1` 表示到期单调秒（64 位饱和加法防溢出），同时用于保护未过期的全池缺失负缓存行 |
| | `28` | `1 B` | `revision`（`uint8_t`） | 内部修订版本号：每次就绪写入、单实例失效或全池移除均递增，供后台清理与并发更新校验行版本 |
| | `29` | `1 B` | `state_len`（`uint8_t`） | 低 4 bit 存 `inline_len`（内联有效槽数 `0..4`），高 4 bit 存 `pool_state`（`PoolState` 枚举 `0/1/2`） |
| | `30` | `1 B` | `media`（`uint8_t`） | `MediaMask` 位掩码（`0..7`）；因 `ChunkRow` 含 8 B 指针需 8 字节对齐，末尾 4 个 1 字节字段刚好填满 `28..31` 凑齐 32 B，因此 `pool_state` 与 `media` 无需再跨字段位压缩，保留直接字节读写效率 |
| | `31` | `1 B` | `referenced`（`ClockRef`，1 B `mutable std::atomic<uint8_t>`） | 分桶 Clock 淘汰访问标记位：读路径在共享锁内原子置 `1`，淘汰扫描时清 `0` 给予二次机会，零数据竞争 |

样例记录（对应 `ChunkTable #A`）：

| Key：`chunk_hash`（32 B） | `pool_state` | `media` | `instances`（本地有副本的 `inst_id`） | 业务含义 |
|---|---:|---:|---|---|
| `dc7cd136...`（块 0） | `2` | `0` | `[1, 2]` | `prefill-0(1)` 与 `decode-0(2)` 本地都有副本 |
| `6a2573c8...`（块 1） | `2` | `0` | `[1]` | 仅 `prefill-0(1)` 本地有；`decode-0(2)` 可从共享池拉取 |
| `eb4d29dc...`（块 2） | `1` | `1` | `[]` | DRAM 池已无副本，3FS（`media=1`）上有副本 |
| *未收录的块 3* | `0`（隐式） | `0` | `[]` | 索引未知该块 |

### 表 4：会话状态表（`SessionTable`）

与 `ChunkTable` 同级的独立分桶哈希表（默认 64 分桶，默认上限 `100,000` 条活跃会话），承接 [`D8-joint-scheduling.md`](D8-joint-scheduling.md) 的会话亲和选路与 L0/L1/L2 主动生命周期视图。表主键采用纯单键 **`session_id`**（透明 `string_view` 查找，零堆字符串分配），独立子会话直接对应独立 `session_id`；同 `session_id` 并发分叉通过 `POST /sessions/upsert` 可选布尔位 `merge_prefix=true` 做增量并集兜底。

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

**`SessionTable` 定稿字段表（含写方、读方与串联业务流程）**：

| 区域 | 字段名 | 类型与上限 | 写方 | 读方 | 串联业务流程 |
|---|---|---|---|---|---|
| **Key** | `session_id` | `std::string`（`<= 256 B`） | Router / 会话编排器（`POST /sessions/upsert`） | Router（`POST /query*`）、D8 调度器（`/sessions/get`） | 单键唯一标识一条会话，支撑零堆分配透明查找与跨轮亲和关联 |
| **核心 7 项** | `model_spec` | `std::string`（`<= 256 B`） | Router / 会话编排器（携带非空 `prefix_hashes` 时必填） | `BlockRefTable`、Router、控制面 | 绑定块引用计数命名空间作用域；`merge_prefix=true` 时禁止跨模型混并前缀（返回 `400`） |
| | `prefix_hashes` | `std::vector<Digest32>`（保序去重，`<= 4096` 块） | Router / 会话编排器（`merge_prefix=false` 覆盖 diff；`merge_prefix=true` 并集追加） | `BlockRefTable`、控制面（`/sessions/get`） | 驱动 `BlockRefTable` 活跃引用计数增减；`/query*` 仅返回 `prefix_len` 零拷贝视图 |
| | `last_instance_name` | `std::string`（`<= 256 B`） | Router（请求完成后回写最近执行实例名） | Router（L0 选路亲和）、D8 L2 迁移决策 | 为多轮连续请求提供上次执行实例亲和提示 |
| | `last_inst_id` | `uint32_t`（4 B） | `IndexEngine` 写入时按 `InstanceDirectory` 自动解析（显式传入时校验一致） | `SessionTable::get_view`（按快照 O(1) 计算 `last_instance_live`） | 实例原地重启换号后瞬时将 `last_instance_live` 翻为 `false`，杜绝重启 ABA 误路由 |
| | `expires_at_sec` / `ttl_sec` | `uint32_t` × 2（单调秒，默认 TTL `3600 s`） | Router / D8 L1 保留策略（`ttl_sec=0` 立即删除并释放引用） | 查询判活、Clock 淘汰、后台周期 GC | 防止会话表无限膨胀，并在会话长期静默到期时自动释放 `BlockRefTable` 引用并产出零引用 Hint |
| | `updated_at_sec` | `uint32_t`（单调秒） | `SessionTable` 每次 `upsert` 自动写入 | D8 L1/L2 调度器、运维观测 | 衡量会话静默时长，辅助停顿超时判定与生命周期迁移 |
| **D8 主动生命周期（共 9 B）** | `state` | `SessionState`（1 B，`0..6`） | Router / D8 L1 状态机 | Router、D8 L1/L2、Clock 淘汰器 | 对接 D8 §5.2 七态主循环；`kPaused(2)`/`kRetained(3)` 指导保活降层，`kMigrating(6)` 标记搬迁中，`kClosed(5)` 优先淘汰 |
| | `eta_ms` | `uint32_t`（4 B，默认 `0`） | 会话编排器 / Agent 框架（工具调用或等待输入预估停顿毫秒） | D8 L1 主动预留/降层/预热调度器 | 评估轮间停顿窗口：停顿短则保持 DRAM 驻留，停顿长则提前降层至二级介质并在到期前预热回填 |
| | `reuse_prob` | `float`（4 B，默认 `0.0f`，校验有限数且 `∈ [0.0, 1.0]`） | D8 L1 收益估计器 / 编排器 | D8 L1/L2 保留与搬迁优先级决策 | 量化后续轮次继续复用该会话前缀的概率，决定共享池紧张时的保活与下线搬迁优先级 |
| **淘汰元数据** | `referenced` | `ClockRef`（1 B `std::atomic<uint8_t>`） | 读路径 `shared_lock` 原子置 `1`，淘汰扫描清 `0` | 分桶 Clock 淘汰器 | 满容时零写锁竞争记录访问热度，优先淘汰过期与 `kClosed(5)` 条目 |

样例记录：

| Key：`session_id` | `model_spec` | `last_instance_name` / `last_inst_id` | `state` | `eta_ms` | `reuse_prob` | `prefix_hashes` |
|---|---|---|---:|---:|---:|---|
| `"agent-42"` | `"qwen3-v1-b128-bf16"` | `"decode-0"` / `2` | `2` (`kPaused`) | `250` | `0.90` | `[块0, 块1, 块2]` |
| `"agent-42-sub1"` | `"qwen3-v1-b128-bf16"` | `"decode-0"` / `2` | `1` (`kActive`) | `0` | `0.80` | `[块0, 块1, 块3]` |

- **零拷贝热路径视图**：`/query` 与 `/query_by_hash` 通过 `SessionTable::get_view` 只读出轻量 `SessionView`（`found`、`session_id`、`model_spec`、`last_instance_name`、`last_inst_id`、`last_instance_live`、`prefix_len`、`state`、`eta_ms`、`reuse_prob`、`updated_at_sec`、`expires_at_sec`、`ttl_sec`、`directory_epoch`），全程不拷贝 `prefix_hashes` 向量，并复用本次查询已取得的线程本地实例快照 O(1) 计算 `last_instance_live`。

### 表 5：块引用计数表（`BlockRefTable`）

与 `ChunkTable`、`SessionTable` 同级的独立分桶投影表（默认 64 分桶），专门追踪「当前有哪些逻辑块正被活跃会话引用」，并在引用归零时产出**可回收提示（Hint）**，同时保持 `ChunkRow` 32 B 零改动。

| 子结构 | Key | Value | 作用与约束 |
|---|---|---|---|
| 模型名驻留表 | `model_spec`（字符串） | `model_id`（`uint32_t`） | 将变长 `model_spec` 驻留为 4 B 内部整数，避免每个块条目重复保存字符串 |
| 分桶引用计数表（64 分桶） | `{chunk_hash (32 B), model_id (4 B)}` | `ref_count`（`uint32_t`） | 仅保存 `ref_count >= 1` 的活跃引用块，引用归零即刻擦除；未被引用的冷块占用 **0 B** |
| 有界零引用 Hint 队列 | FIFO 环形双端队列 | `{model_spec, chunk_hash, released_at_sec}` | 收集 `upsert`（`merge_prefix=false`）/`delete`/`ttl_sec=0`/Clock 淘汰/后台 GC 触发的全部归零块及释放单调秒；默认容量上限 `65,536`（满时丢弃最旧条目并累加 `zero_ref_dropped_total` 防止 OOM） |

**精确 diff、并行分叉兜底与 Hint 语义保障**：
1. **单会话去重**：`SessionTable::upsert` 写入前对 `prefix_hashes` 保序去重，同一会话传入重复块哈希值只计 1 次引用，杜绝计数虚高。
2. **覆盖/压缩精确 diff（`merge_prefix = false`，默认）**：计算 `added = new \ old`、`removed = old \ new`（多轮纯追加走 O(Δ) 快路径），仅对真正脱离该会话的块执行 `ref_count--`，仍在保留列表中的共享块（如 `块0`）引用计数保持平稳不抖动。
3. **同 `session_id` 并行分叉兜底（`merge_prefix = true`）**：当旧记录存在且未逻辑过期、且 `model_spec` 一致时，仅对 `prefix_hashes` 执行保序去重并集追加（校验并集 `<= 4096` 块，超限抛错返回 HTTP `400`），仅对新增块执行 `ref_count++`，绝不扣减旧分叉块引用；其余标量字段（`last_instance_name`、`last_inst_id`、`state`、`eta_ms`、`reuse_prob`、`ttl_sec`）仍按全量 upsert 语义更新。若旧记录不存在或已逻辑过期，先清理过期旧引用后视为空集写入（绝不把过期旧块误并入新会话）；若旧记录存在、未过期且非空但请求切换了不同 `model_spec`，直接返回 HTTP `400` 禁止跨模型混并。
4. **`zero_ref` 可回收 Hint 与消费端二次复核**：引用归零仅解除活跃会话保护，语义为**可回收提示（Hint）**；`POST /sessions/drain_zero_ref` 弹出前再次确认 `ref_count == 0` 并批内去重（若已被新会话重引用则自动抑制），控制面拿到 Hint 后可叠加公共前缀白名单（如无 `session_id` 流量共享的公共 System Prompt）或容量水位策略决定是否触发 Mooncake 主动删除。

---

## 3. 核心操作流程

下面通过 Mermaid 时序图与流程图展示 5 类核心路径，覆盖实例与模型规格注册、块与会话联合查询、`compact` 覆盖与 `merge_prefix` 并行分叉兜底、会话回收触发零引用 Hint，以及实例重启隔离与后台清理的完整闭环。

### 流程 1：实例注册、模型规格注册与逻辑块写入就绪

```mermaid
sequenceDiagram
    participant Inst as 推理实例 / KVCM 控制面
    participant API as 统一索引 HTTP 入口
    participant Dir as 实例目录
    participant Map as 模型规格映射
    participant CT as 块状态表

    Inst->>API: POST /models/register (model_spec, kv_dtype, block_size, hash_seed)
    API->>Map: 幂等创建或校验逻辑模型规格（缺省继承启动 model_defaults），分配目标块表
    Map-->>API: 返回规范化模型规格配置
    API-->>Inst: 200 OK

    Inst->>API: POST /instances/register (prefill-0, run-a1)
    API->>Dir: 校验下线黑名单，分配单调 inst_id=1，原子发布新快照并落盘高水位
    Dir-->>API: inst_id=1, directory_epoch
    API-->>Inst: 200 OK (inst_id=1)

    Inst->>API: POST /batch_mark_ready (model_spec, prefill-0, [块0, 块1])
    API->>Dir: 解析 prefill-0 → inst_id=1 并校验在线
    API->>CT: 按分桶升序加写锁，二次校验在线后写入 pool_state=2 与 inst_id=1
    CT-->>API: applied=2, skipped_dead=0
    API-->>Inst: 200 OK
```

### 流程 2：Router 块前缀与会话状态联合查询

```mermaid
sequenceDiagram
    participant Router as Router (L0/L1)
    participant API as 统一索引 HTTP 入口
    participant Dir as 实例目录
    participant CT as 块状态表
    participant ST as 会话状态表

    Router->>API: POST /query 或 /query_by_hash (model_spec, candidates, 块序列, 可选 session_id)
    API->>Dir: 无锁读取线程本地快照，将候选实例名翻译为在线 inst_id
    API->>CT: 按逻辑块顺序分桶读锁点查，聚合 pool_prefix / local_prefix / fillable_prefix / ranges
    opt 请求携带 session_id
        API->>ST: 单键透明查找 session_id 获取零拷贝轻量视图
        ST->>Dir: 复用同一快照 O(1) 校验 last_inst_id 是否在线
        ST-->>API: SessionView (state, eta_ms, reuse_prob, last_instance_live, prefix_len, directory_epoch)
    end
    API-->>Router: 200 OK (块命中视图 + 可选 session 快照；未传 session_id 时省略 session 字段)
```

### 流程 3：跨会话共享前缀、`compact` 精确 diff、`merge_prefix` 兜底与零引用 Hint 消费

```mermaid
sequenceDiagram
    participant Router as Router / D8 调度器
    participant ST as 会话状态表
    participant BR as 块引用计数表
    participant CP as KVCM 控制面
    participant MC as Mooncake 共享池

    Note over Router,BR: 1. 两条独立会话共享前缀 [块0, 块1]
    Router->>ST: POST /sessions/upsert (s1, prefix=[块0, 块1, 块2])
    ST->>BR: 去重增量 [块0, 块1, 块2] → ref: 块0=1, 块1=1, 块2=1
    Router->>ST: POST /sessions/upsert (s2, prefix=[块0, 块1, 块3])
    ST->>BR: 去重增量 [块0, 块1, 块3] → ref: 块0=2, 块1=2, 块2=1, 块3=1

    Note over Router,BR: 2. s1 触发 compact 重写（默认 merge_prefix=false，前缀变为 [块0, 块5]）
    Router->>ST: POST /sessions/upsert (s1, merge_prefix=false, prefix=[块0, 块5])
    ST->>BR: 精确 diff: added=[块5], removed=[块1, 块2]（块0 保持不变）
    BR-->>ST: 块1: 2→1（受 s2 保护）；块2: 1→0（擦除并入零引用 Hint 队列）
    ST-->>Router: 200 OK (zero_ref_hashes=[块2], zero_ref_model_spec)

    Note over Router,BR: 3. 同 session_id 并行分叉兜底（merge_prefix=true，增量并入 [块0, 块4]）
    Router->>ST: POST /sessions/upsert (s1, merge_prefix=true, prefix=[块0, 块4])
    ST->>BR: 校验同 model_spec 且并集 <= 4096；仅对新增块 块4 执行 +1，不扣减 块5
    ST-->>Router: 200 OK (prefix_len=3, zero_ref_hashes=[])

    Note over CP,MC: 4. 控制面消费可回收 Hint 并结合公共前缀策略裁决
    CP->>BR: POST /sessions/drain_zero_ref (model_spec, max_items)
    BR->>BR: 二次复核 ref_count == 0 并批内去重（重引用块自动抑制）
    BR-->>CP: items=[{model_spec, 块2, released_at_sec}]
    CP->>MC: 过滤公共前缀白名单后，按物理分片执行主动删除或降层
```

### 流程 4：会话删除、TTL 到期与满容淘汰产出零引用可回收 Hint

```mermaid
flowchart LR
    T1["显式删除<br/>POST /sessions/delete"] --> Rel["扣减旧会话全部 prefix_hashes 引用计数"]
    T2["立即失效<br/>upsert 传 ttl_sec = 0"] --> Rel
    T3["满容淘汰<br/>分桶 Clock 优先回收过期 / kClosed"] --> Rel
    T4["后台周期 GC<br/>读锁扫干净桶，脏桶写锁清理过期会话"] --> Rel

    Rel --> Check{"块引用计数是否归零？"}
    Check -->|"ref_count > 0<br/>（其他活跃会话仍在共享）"| Keep["保留引用条目，持续保护共享前缀"]
    Check -->|"ref_count == 0"| Erase["从引用表立即擦除（冷块零内存）"]
    Erase --> Out1["写/删接口同步返回 zero_ref_hashes（Hint）"]
    Erase --> Out2["写入有界零引用 Hint 队列<br/>供控制面经 POST /sessions/drain_zero_ref 结合策略裁决"]
```

### 流程 5：推理进程原地重启隔离、迟到事件拦截与后台清理

```mermaid
sequenceDiagram
    participant Old as 旧推理进程 decode-0 (run-b1)
    participant New as 新推理进程 decode-0 (run-b2)
    participant Dir as 实例目录
    participant CT as 块状态表 / 会话表
    participant GC as 后台周期清理线程

    New->>Dir: POST /instances/register (decode-0, run-b2)
    Dir->>Dir: 分配全新 inst_id=4，将旧 inst_id=2 移出在线集合并加入下线黑名单（300 s）
    Dir-->>New: 200 OK (inst_id=4, replaced_inst_id=2)

    Note over Dir,CT: O(1) 瞬时隔离：块表查询新编号 4 命中 0 块；会话表旧编号 2 立即返回 last_instance_live=false

    Old->>Dir: 迟到写入 batch_mark_ready(inst_id=2) 或旧代次重注册(decode-0, run-b1)
    Dir-->>Old: 在线判活失败 / 命中下线黑名单 → 立即忽略或拒绝，零 ABA 污染

    GC->>CT: 低速轮转分桶，剔除已下线 inst_id=2、回缩溢出向量、删除过期空行与过期会话
    GC->>Dir: 清理超过 300 s 保留期的下线黑名单条目
```

---

## 4. 数据结构选型与开源参考

### 4.1 关键技术选型论证

1. **块状态表采用分桶平铺哈希表，不构建前缀树（Radix Tree）**：
   - **中间块独立驱逐**：Mooncake 共享池按块级租约与容量淘汰，任意中间块都可能先于后缀块被单独驱逐，不满足前缀树「中间节点失效即可级联删整棵子树」的前提。
   - **事件载荷与内存放大**：全局 `removed` 事件只携带单块哈希值，不含父块哈希值。维护前缀树需额外挂一张覆盖全量块哈希值的辅助映射（`chunk_hash → tree_node`）才能 O(1) 定位节点，带来约 2–3× 内存开销与路径锁竞争。
   - **与前缀查询天然契合**：请求查询按前缀顺序生成链式块哈希值序列 `[B0, B1, ..., Bn]`，对 256 分桶平铺哈希逐块 O(1) 点查并在仅长度模式首次池 miss 时早停，既完整表达连续前缀命中语义，又将 100 万块净增内存控制在 `85–90 B/块`。
2. **实例失效采用逻辑编号门控 + 异步清理，不维护「实例 → 块」反向索引**：
   - **内存与写放大**：维护每台实例持有的全部块清单会为每份副本额外增加一条反向边（约 40–80 B/副本），并在每次 `READY` 写入或单块淘汰时争抢实例级写锁。
   - **故障重启需 O(1) 瞬时隔离**：单台实例可关联数十万至上百万块；采用单调递增且永不复用的 `inst_id` 将实例生命周期状态收敛到几 KB 的实例目录，重启时 O(1) 换号立即在块表与会话表读路径屏蔽全部旧副本，死编号留待后续写覆盖与后台分桶 GC 低速回收。
3. **`SessionTable` 单键极简建模 + 同级 `BlockRefTable` 严守 32 B `ChunkRow`**：
   - 块表（百万至千万级）按内容哈希值寻址，会话表（万至十万级）按单键 `session_id` 寻址（精简至核心 7 项 + D8 主动生命周期 9 B），引用计数表仅容纳活跃会话持有的热块（归零即删）。三表同级物理隔离，既保证 `ChunkRow` 固定 32 B（1 条缓存行容纳 1 对 `Key + Value`），又通过 `merge_prefix` 兼顾覆盖压缩与同 ID 并行分叉兜底。

### 4.2 相关开源项目与内部设计对照

| 参考项目 | 源码符号 / 文档位置 | 借鉴点 | 差异与本服务取舍 |
|---|---|---|---|
| **SGLang `#29173`** | `mem_cache/unified_cache/session_ref_tracker.py::UnifiedSessionRefTracker`、`unified_tree_core.py::_session_lru_predicate`、`http_server.py::close_session` | 以单键 `session_id` 追踪块级活跃引用、保护共享前缀并支持会话关闭时主动释放引用 | SGLang 在单实例引擎内的前缀树节点上维护 `session_ref` 软保护；本服务面向管理面全局共享池平铺块表，采用同级独立 `BlockRefTable`（冷块零内存）对单键 `session_id` 做精确 diff / `merge_prefix` 并集，并产出有界零引用 Hint 队列供控制面结合公共前缀策略裁决 |
| **vLLM `#48501` / `#51428`** | `docs/research/vllm/kv-session-roadmap.md`（`session_id`、`SessionPrefixIndex`、`v1/kv_hints/protocol.py`） | 将会话身份、生命周期提示与块级内容寻址解耦，由控制面掌握全局内存图与生命周期策略 | vLLM `#48501`/`#51428` 仍为单实例引擎侧坐标与 hint RFC；本服务直接在管理面统一索引落地跨实例单键 `SessionTable`（含 D8 `state`/`eta_ms`/`reuse_prob`）与同级 `BlockRefTable` 投影，供 Router 与控制面直接消费 |
| **本仓 `D8`** | [`D8-joint-scheduling.md`](D8-joint-scheduling.md) §3.2、§5.2（L0/L1/L2 三环与 7 态会话生命周期） | 会话表承载 L0 亲和与 L1/L2 `state`/`eta_ms`/`reuse_prob` 主动生命周期信号，索引层仅维护派生块级引用投影 | 本服务将 `SessionTable` 收敛为纯单键 `session_id`，并通过 `merge_prefix` 兼容并行分叉回写，`ChunkTable` 零感知会话 |
| **阿里 Tair KVCM** | `kv_cache_manager/meta/meta_local_backend.h::MetaLocalBackend`、`meta_indexer.h::MetaIndexer` | 分桶平铺哈希 + `std::shared_mutex`；小集合内联、大集合溢出堆分配并在回落后主动释放回缩；无反向索引，靠读门控 + 后台周期清理；`HOST_DOWN` 黑名单拦截迟到事件 | Tair KVCM 持有数据面物理元数据（含 `LocationSpec` 与物理 URI，每键约 320–400 B）；本服务只存逻辑块状态，每行 `ChunkRow` 固定 32 B（含 32 B Key 共 64 B） |
| **NVIDIA Dynamo FlashIndexer** | `lib/router/kv-indexer/src/positional.rs::PositionalIndexer`、`registry.rs::IndexRegistry` | 路由索引只存逻辑块，按 `CacheSemanticsId`（对应 `model_spec`）分表隔离；小扇出内联 + 大扇出溢出 | Dynamo 默认前缀树依赖引擎连续事件流并维护每 worker 反向表；本服务面向共享池独立驱逐，采用分桶平铺哈希且无反向索引 |
| **LMCache `mp_coordinator`** | `lmcache/v1/mp_coordinator/ingest/event_gate.py::EventGate` | 严格递增 `incarnation` 与 `_departed` 下线黑名单，防止同名实例原地重启产生 ABA | LMCache `KeyDirectory` 将 `kv_rank` 编入 `ObjectKey` 并维护按实例反向索引；本服务不记录 rank 分片，无反向索引 |

---

## 5. 并发与资源防护设计

### 5.1 实例目录（`include/kvcm_index/instance_directory.h`）

- **只读快照与线程本地缓存**：低频注册、注销或清理下线黑名单时，在写互斥锁内复制新只读 `Snapshot`，通过 C++20 `std::atomic<std::shared_ptr<const Snapshot>>`（`memory_order_release`）原子发布并递增 64 B 对齐的 `epoch_`。热路径通过 `(dir_id_, epoch_)` 线程本地缓存复用快照，稳态查询只需一次 `epoch_.load(acquire)`，无跨核锁竞争与引用计数争抢。
- **高水位持久化**：配置 `--high-water-path` 后，每次分配新 `inst_id` 通过 `.tmp` + `fsync` + `fclose` 检查 + `rename` + 父目录 `fsync` 原子落盘最大已分配编号与 `manager_epoch`；启动加载时仅在文件不存在（`ENOENT`）时从 `1` 初始化，遇到权限/I/O 错误或格式损坏直接拒绝启动。

### 5.2 块状态表内联回缩与 Clock 淘汰（`include/kvcm_index/chunk_table.h`）

- **分桶平铺哈希与免二次散列**：默认 `256` 桶（支持 `[1, 65536]` 内任意 2 的幂），每桶 64 B 对齐 `std::shared_mutex` + `ankerl::unordered_dense::map<Digest32, ChunkRow, Digest32Hash>`。`Digest32` 前 8 B 通过 `using is_avalanching = void;` 直接作桶内哈希，次 8 B（偏移 `8..15`）作分桶路由。
- **内联与溢出自动回缩**：
  - **内联态（`overflow == nullptr`，`inline_len <= 4`）**：写操作单趟扫描 4 槽，顺路剔除已下线 `inst_id` 并就地覆写空槽；仅当 4 槽全在线且写入第 5 个在线实例时才在堆上分配有序 `std::vector<uint32_t>`（初预留 8 槽）。
  - **溢出回缩**：写时顺路压实、失效、全池移除或后台清理后，存活副本数 `<= 4` 时将元素搬回 `inline_ids[4]` 并调用 `overflow.reset()` 释放堆内存。
- **分桶 Clock 淘汰与负缓存保护**：基于 `unordered_dense::map::values()` 连续数组实现，无额外链表指针；分桶达到容量上限时优先回收过期或无活副本且无有效负缓存的行，再按二次机会淘汰冷块。未过期的 `kAbsent` 负缓存行（`deadline_sec > now_sec`）受保护，到期后回收。

### 5.3 会话表、块引用计数表与无死锁锁序（`session_table.h` / `block_ref_table.h`）

- **严格无环跨表锁序**：全服务遵循单一固定加锁层次，彻底杜绝死锁：
  1. `SessionTable::Shard::mu`（单次操作仅持单个会话分桶锁）；
  2. `BlockRefTable::model_intern_mu_`（将 `model_spec` 解析或驻留为 `uint32_t model_id` 后立即释放，绝不跨分桶锁持有）；
  3. `BlockRefTable::Shard::mu`（在锁外按分桶号升序分组排序，每次仅持一个引用分桶锁完成增减与零引用收集）；
  4. `BlockRefTable::queue_mu_`（叶级互斥锁，仅用于有界零引用 Hint 队列入队与消费弹出，锁内不回调任何其他表）。
- **原子游标干净桶零写锁 GC**：`SessionTable` 每桶的 `gc_cursor` 与 `gc_sweeps` 均为 `std::atomic`，后台 GC 在 `shared_lock` 下完成扫描与游标推进，干净分桶全程零写锁；仅对存在过期会话的脏桶加 `unique_lock` 复核删除，并在同一临界区内同步释放对应块引用计数。
- **容量与输入防护**：强制校验所有字符串长度上限、枚举范围（`state ∈ [0, 6]`、`media <= 7`、`reuse_prob ∈ [0.0, 1.0]` 且有限数）、分桶数合法性（2 的幂）与列表长度上限（`prefix_hashes <= 4096`，含 `merge_prefix=true` 合并后的并集上限校验）；`SessionTable` 与零引用 Hint 队列均设硬容量上限，防止 DoS 或 OOM。
- **块表批量写锁序与二次判活**：`batch_mark_ready` 与批量失效/移除均在锁外按分桶号排序分组，按升序逐桶加锁，并在拿到分桶写锁后检查 `dir.epoch()` 变更并二次判活。

---

## 6. HTTP/1.1 JSON 接口

服务基于 `cpp-httplib` 与 `nlohmann/json` 实现多线程 HTTP/1.1 接口，启用 `TCP_NODELAY`、Keep-Alive、请求体上限（默认 `16 MiB`）与线程池队列上限（默认 `4096`）。参数与 JSON 格式错误返回 HTTP `400`，目标会话不存在或已过期返回 HTTP `404`，服务端 I/O 或内部异常返回 HTTP `500`。

| 分类 | 端点 | 核心入参 | 核心响应 |
|---|---|---|---|
| **联合查询** | `POST /query` | `decision_id?, model_spec, session_id?, candidates[{instance_name, incarnation?}], include_ranges?, token_ids[]` | `decision_id, model_spec, directory_epoch, block_size, pool_prefix_tokens, candidates[...]`；传入 `session_id` 时附加 `session` 快照（`found, session_id, model_spec, last_instance_name, last_inst_id, last_instance_live, prefix_len, state, eta_ms, reuse_prob, updated_at_sec, expires_at_sec, ttl_sec, directory_epoch`；未传 `session_id` 时省略 `session` 字段，100% 向后兼容） |
| **联合查询** | `POST /query_by_hash` | 同上，将 `token_ids` 换为 64-hex `seq_hashes[]` | 同上 |
| **写入就绪** | `POST /batch_mark_ready` | `model_spec, instance_name/inst_id, incarnation?, digests[], media?, ttl_sec?` | `applied, skipped_dead, inst_id, directory_epoch` |
| **池状态对账** | `POST /batch_apply_pool_status` | `model_spec, items[{digest, pool_state, media?, ttl_sec?}]` | `applied` |
| **单实例失效（目标态预留接口）** | `POST /batch_invalidate_instance` | `model_spec, instance_name/inst_id, incarnation?, digests[]` | `updated, not_found`（只清该 `inst_id` 本地副本，保留 `pool_state`；**目标态预留接口**：当前 KVCM 控制面尚未接通单实例读池失败上报通路，现状依赖全池 `removed` 事件、低频对账与 TTL 兜底） |
| **全池移除** | `POST /batch_remove_pool` | `model_spec, digests[], ttl_sec?` | `removed, not_found`（置 `pool_state=absent`、清全实例槽、递增 `revision`） |
| **会话写入 / 压缩 / 并集** | `POST /sessions/upsert` | `session_id, model_spec?, last_instance_name?, last_inst_id?, state?, eta_ms?, reuse_prob?, ttl_sec?, merge_prefix?（默认 false）, prefix_hashes?`（携带非空 `prefix_hashes` 时必填非空 `model_spec`，否则 `400`；`merge_prefix=false` 覆盖并做精确引用 diff；`merge_prefix=true` 仅对 `prefix_hashes` 增量并入并集且校验同 `model_spec` 及并集 `<= 4096`，其余标量字段按全量 upsert 语义更新，超限或跨模型返回 `400`） | `session_id, stored, created, expired_immediately, last_inst_id, last_instance_live, prefix_len, expires_at_sec, updated_at_sec, directory_epoch, zero_ref_hashes[], zero_ref_model_spec?`（`zero_ref_hashes` 为可回收 Hint，非空时附带 `zero_ref_model_spec`） |
| **会话查询** | `POST /sessions/get` | `session_id` | 命中返回 `200` 及完整 `SessionRecord`、`last_instance_live`、`directory_epoch`；不存在或已过期返回 `404` |
| **会话删除** | `POST /sessions/delete` | `session_id` | 成功返回 `200 {session_id, deleted:true, zero_ref_hashes[], zero_ref_model_spec?}`；不存在或已过期返回 `404` |
| **消费零引用 Hint 队列** | `POST /sessions/drain_zero_ref` | `max_items?（默认 1024，上限 65536）, model_spec?（可选过滤）` | `items[{model_spec, digest, released_at_sec}], remaining, dropped_total`（弹出后二次复核 `ref_count == 0` 并批内去重，作为可回收 Hint 交由控制面策略裁决） |
| **块引用计数查询** | `POST /blocks/ref_counts` | `model_spec, digests[]` | `model_spec, ref_counts[]`（与 `digests` 逐项对齐，未引用块返回 `0`） |
| **实例注册 / 注销** | `POST /instances/register`、`POST /instances/unregister` | `instance_name, incarnation`（注销时 `incarnation` 可选） | 分配或注销结果、`inst_id`、`replaced_inst_id`、`directory_epoch` |
| **模型规格注册** | `POST /models/register` | `model_spec, model_id?, kv_dtype?, block_size?, hash_seed?, num_shards?, max_chunks?`（未传可选属性默认继承服务启动参数 `model_defaults`） | 规范化后的模型规格配置（相同属性幂等，冲突返回 `400`） |
| **运维观测** | `GET /healthz`、`GET /stats` | — | 健康状态 / 块表统计（`model_count`、`per_model`）、在线实例数与黑名单数、活跃会话数、引用块数（`referenced_blocks`）与零引用 Hint 队列统计、进程 RSS |

**`ranges` 状态枚举与查询不变量**：
- 本地命中块不写入 `ranges`；其余块按连续相同 `(state, media)` 合并为半开区间 `[start, end)`，其中 `state ∈ {"remote", "media_only", "missing", "unknown"}`，`media` 为 `MediaMask` 数字枚举（`0..7`）。
- 仅长度模式（`include_ranges=false`）在首次池 miss 时早停；`/query` 在该模式下按 `8 → 16 → 32 → ... → 512` 块倍增批算 SHA-256，减少无效哈希计算。
- `/query` 与 `/query_by_hash` 传入 `session_id` 时：命中返回 `session.found=true` 及轻量快照；未命中或已过期仍返回 HTTP `200`（附带块命中结果）且 `session={session_id, found:false, directory_epoch}`。
- 响应恒满足 `0 <= local_prefix_tokens <= fillable_prefix_tokens <= pool_prefix_tokens <= num_full_blocks * block_size`。

---

## 7. 协议兼容基线

1. **vLLM 0.30.0 链式 SHA-256 哈希**：
   - `VllmChainHasher` 复刻 CPython `pickle protocol 5`（含 `PROTO 5`、`FRAME`、`SHORT_BINUNICODE`/`BINUNICODE(0x58)` 及 `>= 64 KiB` 独立字符串省略 `FRAME` 规则、`SHORT_BINBYTES`、`BININT1/BININT2/BININT/LONG1`、`EMPTY_TUPLE`/`TUPLE1..3`/`MARK..TUPLE`、`MEMOIZE`），结合 OpenSSL `EVP_MD_CTX` SHA-256（自动启用 x86_64 SHA-NI 与 aarch64 ARMv8 Crypto 硬件指令）；当前支持纯文本块（三元组 `(parent, tuple(chunk), extra_keys)` 中 `extra_keys` 固定为 `None`）。
   - OpenSSL 3.0+ 环境下通过进程级 RAII 单例缓存 `EVP_MD_fetch(nullptr, "SHA256", nullptr)`（退出时 `EVP_MD_free` 释放；OpenSSL 1.1.x 回退 `EVP_sha256()`），避免高频哈希路径重复查询 provider。
   - 默认 `hash_seed="vllm-none-hash"`（对应未设 `PYTHONHASHSEED`），同时支持 `"0"`（对应 `PYTHONHASHSEED=0`）。
   - 对 `range(256)`、`block_size=128` 的两块哈希值与 vLLM 0.30.0 / vllm-ascend 0.30.0 逐字节一致（已纳入单元测试门禁）：
     - `seed="vllm-none-hash"`：`dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02`、`6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770`
     - `seed="0"`：`de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301`、`e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678`
2. **Mooncake `v0.3.13.post1` 兼容**：
   - Admin `GET /batch_query_keys`（零副作用、不续租、不触发 SSD 晋升）与 `GET /get_segments_detail` 字段完整兼容，可供低频抽样对账写入 `POST /batch_apply_pool_status`。
   - 若预编译 `mooncake_master` 未开启 ZMQ 发布器，安装 `libzmq` 开发包并以 `-DENABLE_KV_EVENTS=ON` 重编即可启用，无需修改 Mooncake 源码。

---

## 8. 实测性能与构建方式

### 8.1 Kunpeng 920 (`aarch64`) 100 万块 + 10 万单键会话纯 CPU 实机复测

测试环境：昇腾服务器纯 CPU 容器（Kunpeng 920 5250，192 核 / 8 NUMA，HCE 3.0 `aarch64`，`g++ 12.3.1`，OpenSSL `3.0.12`，Release C++20 `-Wall -Wextra -Wpedantic -Werror` 构建 0 告警，`ctest` 15/15 全通，耗时 `1.05 s`），真实 `vllm v0.30.0`（`POST /models/register` + `model_spec`）纯 CPU 哈希链对拍（默认 seed、`"0"`、`len=300`、`len=70000`）7/7 逐字节一致。

**`ChunkTable` 100 万块基准**（1,000,032 块 × 256 分桶 × 8 候选实例 × 32 块/请求 / 4,096 token，32 HTTP 线程，`Errs = 0`，`ChunkRow == 32 B`）：

| 指标 | 测试条件 | 实测结果（Kunpeng 920） |
|---|---|---|
| **100 万块建表耗时** | 单进程，全内联（`overflow=0`） | `0.45 s` |
| **100 万块进程内存（RSS）** | 单进程总计 / 净增（`sizeof(ChunkRow) == 32 B`） | `89.68 MiB` 总计 / `85.33 MiB` 净增（`89.47 B/块`） |
| **进程内 `query_by_hash` (len / ranges)** | 16c / 32c，32 块/请求 | 16c `981.1k` / `884.4k QPS`（P99 `0.032` / `0.032 ms`）；32c `1,013.3k` / `1,079.2k QPS`（P99 `0.079` / `0.063 ms`） |
| **进程内 `query_tokens` (len / ranges)** | 32 并发，4,096 token | `388.2k` / `381.8k QPS`（P99 `0.093` / `0.096 ms`） |
| **进程内 `batch_mark_ready (32)`** | 16 并发 / 32 并发 | `1,690.9k req/s`（P99 `0.027 ms`）/ `1,612.7k req/s`（`5,161 万块/秒`，P99 `0.051 ms`） |
| **HTTP `POST /query_by_hash` (len)** | 8 并发 / 32 并发 | `49,114 QPS`（P99 `0.180 ms`）/ `189,952 QPS`（P99 `0.207 ms`） |
| **HTTP `POST /query_by_hash` (ranges)** | 8 并发 / 32 并发 | `43,797 QPS`（P99 `0.217 ms`）/ `173,660 QPS`（P99 `0.224 ms`） |
| **HTTP `POST /query` (len / ranges, 4,096 tok)** | 8 并发 / 32 并发 | 8c `11,497` / `11,397 QPS`（P99 `0.756` / `0.770 ms`）；32c `45,832` / `44,696 QPS`（P99 `0.759` / `0.784 ms`） |
| **HTTP `POST /batch_mark_ready (32)`** | 8 并发 / 32 并发 | `61,246 req/s`（P99 `0.151 ms`）/ `223,737 req/s`（`716 万块/秒`，P99 `0.185 ms`） |
| **动态扩缩 + 重启 ABA + 后台清理压测** | `--mode churn` | `468,237` 次查询，`45,600` 次过期写拦截，`0` ABA 违规，`4,096` 溢出块 100% 自动回缩内联 |

**单键 `SessionTable` + `BlockRefTable` 10 万活跃会话实机基准**（独立进程，`100,000` 条独立 `session_id` × 64 分桶，每会话持有 2 块共享前缀 + 2 块独享块，共 `200,002` 个活跃引用块，32 HTTP 线程，`Errs = 0`）：

| 指标 | 测试条件 | 实测结果（Kunpeng 920） |
|---|---|---|
| **10 万会话建表与内存（RSS）** | 64 分桶，200,002 活跃引用块 | `fill = 0.15 s`，净增 RSS `46.33 MiB`（`485.83 B/会话`） |
| **进程内 `session_get (O(1))`** | 8c / 16c / 32c | `4,868.7k`（P99 `0.002 ms`）/ `8,284.7k`（P99 `0.006 ms`）/ `6,378.2k QPS`（P99 `0.002 ms`） |
| **进程内 `session_upsert (compact)`** | 8c / 16c / 32c | `1,939.2k`（P99 `0.016 ms`）/ `2,786.8k`（P99 `0.029 ms`）/ `1,795.3k QPS`（P99 `0.115 ms`） |
| **进程内 `block_ref_counts (32)`** | 8c / 16c / 32c | `1,044.6k`（P99 `0.016 ms`）/ `1,425.9k`（P99 `0.024 ms`）/ `771.2k QPS`（P99 `0.087 ms`） |
| **进程内 `query_by_hash+session (len)`** | 8c / 16c / 32c | `373.8k`（P99 `0.033 ms`）/ `726.1k`（P99 `0.035 ms`）/ `628.3k QPS`（P99 `0.112 ms`） |
| **HTTP `POST /sessions/get`** | 8 并发 / 32 并发 | `108,689 QPS`（P99 `0.103 ms`）/ `404,958 QPS`（P99 `0.111 ms`） |
| **HTTP `POST /sessions/upsert`** | 8 并发 / 32 并发 | `89,879 QPS`（P99 `0.121 ms`）/ `330,242 QPS`（P99 `0.142 ms`） |
| **HTTP `POST /blocks/ref_counts (32)`** | 8 并发 / 32 并发 | `69,341 QPS`（P99 `0.145 ms`）/ `261,498 QPS`（P99 `0.160 ms`） |
| **HTTP `POST /query_by_hash+session`** | 8 并发 / 32 并发 | `43,044 QPS`（P99 `0.221 ms`）/ `167,322 QPS`（P99 `0.239 ms`） |

### 8.2 x86_64 验证环境全量单测、Sanitizer 与基准（`g++ 13.3.0`，C++20）

- **三套构建门禁**：Release、ASan+UBSan、TSan 三套 `-std=c++20 -Wall -Wextra -Wpedantic -Werror` 构建 0 告警，`ctest` 15/15 全通（覆盖跨会话共享前缀保护、`merge_prefix=false` 精确 diff、`merge_prefix=true` 并集兜底及跨模型/超 4096 块 400 校验、TTL/Clock/GC 回收、重引用抑制与高并发 TSan 零数据竞争、零引用泄漏）。
- **100 万块 `ChunkTable` 内存基线**：`fill = 0.24 s`，`RSS` 总计 `89.77 MiB` / 净增 `84.55 MiB`（`88.66 B/块`，`sizeof(ChunkRow) == 32 B`，全内联 `overflow = 0`）。
- **单键 `SessionTable` + `BlockRefTable` 10 万活跃会话实测**（`100,000` 条独立 `session_id` × 64 分桶，每会话持有 2 块共享前缀 + 2 块独享块，共 `200,002` 个活跃引用块，8 HTTP 线程，`Errs = 0`）：
  - **建表与内存**：`fill = 0.09 s`，`RSS` 净增 `46.12 MiB`（约 `483.66 B/会话`，含 `BlockRefTable` 20 万活跃引用条目）。
  - **进程内吞吐（8 并发）**：`session_get` `7,221.4k QPS`（P99 `0.001 ms`）；`session_upsert (compact diff)` `623.1k QPS`（P99 `0.077 ms`，1c `2,363.0k QPS`）；`block_ref_counts (32)` `612.9k QPS`（P99 `0.016 ms`）；`query_by_hash+session (len)` `387.1k QPS`（P99 `0.016 ms`）。
  - **HTTP/1.1 Keep-Alive（8 线程 / 8 并发）**：`/sessions/get` `90,318 QPS`（P99 `0.180 ms`）；`/sessions/upsert` `79,251 QPS`（P99 `0.208 ms`）；`/blocks/ref_counts (32)` `66,469 QPS`（P99 `0.200 ms`）；`/query_by_hash+session` `40,039 QPS`（P99 `0.380 ms`）。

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
- [`../../docs/research/sglang/agentic-kv-roadmap.md`](../../docs/research/sglang/agentic-kv-roadmap.md)（SGLang `#29173` `UnifiedSessionRefTracker`）
- [`../../docs/research/vllm/kv-session-roadmap.md`](../../docs/research/vllm/kv-session-roadmap.md)（vLLM `#48501`/`#51428` 会话坐标与 `SessionPrefixIndex`）
- [`code-architecture.md`](code-architecture.md)（KVCM 控制面五层代码架构）
- [`D1-router-scheduling.md`](D1-router-scheduling.md) / [`D8-joint-scheduling.md`](D8-joint-scheduling.md) / [`D9-kv-services.md`](D9-kv-services.md)（管理面与控制面边界）
