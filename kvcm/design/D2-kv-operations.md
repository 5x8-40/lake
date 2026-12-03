# D2: KV 调度操作集

- 本文解决什么问题
  - kvcm（独立 KV 管理控制面）需要对池里的 KV 做调度操作（复制、防驱逐、降层、保留、释放）
  - 本文定这些操作的语义、实现机制、失败处理
- 状态：**设计完成**
  - §1 操作集框架：闭环——八项操作业界逐项对照、完备性审计、kvcm 能力边界（只能被动等池的真缺口 2 条，归池侧扩展 vs 无专用 RPC 但组合可达 7 条）
  - §2 pin：`pin(HARD)` 拒绝；lease 保护用 `register_keepalive()`。soft pin = 有条件可用空写（目标版本无 lease gate，走 Case B；方案 1 + **replica id** 关闭地址复用误判；client_id 方案一）。真机见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)。**L2 不接 soft pin**
  - 易混淆：[lease-pin-eviction.md](lease-pin-eviction.md)（lease / soft / hard / 驱逐）
  - §3 demote / promote：停保活 → 满 lease TTL → admin 确认盘副本
  - 协议：`SubmitIntent` 仍是前缀 × 目标；执行走 `PromoteFlow(target=)`。move / pin / demote / remove 无独立 intent
  - §4 retain / release：副本挂在谁身上；无保留身份注册
  - §5 打散与链路：打散是搬到多个 client（可同链路）；切片是发往同一 client 但走多条链路（需多协议 buffer，昇腾不支持）
  - 未决（summary）：P3 源前缀增长；P9 copy 取消
- **版本基线**：mooncake **v0.3.13.post1**（master / client 同版本）
- 版本锚点
  - **v0.3.13.post1**：目标 + 真机冒烟
  - **0.3.11.post1**：历史对照；soft pin 通道 NO
  - **main / v0.3.14-pre+**：有 `has_read_lease` gate，空写不能直接套

## 参考实现

| 参考 | 锚点 | 借什么 | 关键差异 |
|------|------|--------|----------|
| Mooncake master 写路径 | mooncake 仓内 `master_service.cpp::UpsertStart`（@0.3.11） | 已有 key 事后加/解 soft pin 的唯一现成通道：同尺寸 upsert 会顺带设置/清除 soft pin（F3） | 该路径为「覆盖写」设计；本文的「空写」（声明更新但不写数据，只为触发元数据变更）是复用其副作用，非官方用法。**目标版本有条件可用；main/0.3.14 有 lease gate 时不可用** |
| LMCache L2 adapter + coordinator | `lmcache/v1/distributed/l2_adapters/base.py::L2AdapterInterface` + `lmcache/v1/mp_coordinator/`（prefetch/pin/delete/quota；无 move） | 与 kvcm 八项操作近一一对应，操作集合理性的直接证据 | LMCache 无全局强一致元数据（KeyDirectory 是事件派生 hint，owner 验证）；kvcm 有 master 权威视图 |
| KVCR | `src/kvcr/remote_fw_dram.py`（hint/query/fetch 时序）+ Guard 组件 | 传输窗口 pin（`claim/pin`→`release_pin`）；Guard 旁挂进程持池（retain 对照） | KVCR 目的地发起 + 派生索引 hint；kvcm 集中式 + master 权威视图 |

- 八项操作的逐项业界对照见 §1 末；各产品降层机制对照见 §3；mooncake 机制锚点散布在事实基线各 F 条目

## 事实基线（代码核实）

### 背景概念

- **术语：身份与归属**（全文统一口径，括号内代码名；归属问题一律用 client / client_id 直说，不设额外汉语标签）
  - **client**：mooncake 客户端库实例（引擎与 kvcm 各持一个）；**client_id** = 它的身份 UUID（构造时随机生成，F11）
  - **key 的 client_id**：key 元数据的字段 = 最后写入该 key 的 client（代码注释称 owns / belongs to，F6）；用途仅鉴权与 upsert 改写
  - **副本所在 client**：副本数据落在哪个 client 手里——内存副本在 seg 所在 client 手里、盘副本在写盘登记 client 手里（0.3.11 注释称 owner client / `owner_client_id`）、DFS 副本不在任何 client（main 显式化为 `isAffiliatedWith`，F6b）。**副本自身没有 client_id 字段**，「副本属主」是禁用说法——说「副本所在 client」或「副本在某 seg」（后文「副本绑 seg / 绑某 client」的「绑」= 所在）
  - **seg 所在 client**：注册（MountSegment）该 seg 的 client——seg 内存就在它的进程地址空间里；「源 seg 所在 client」「盘副本登记 client」都是「副本所在 client」的派生说法
  - **两个维度正交**：鉴权（Revoke / `BatchReplicaClear` 的client_id 校验）比 key 的 client_id；级联清理走副本所在 client（F6 全图）
- **key 与副本**：池里一把 key 一份元数据（`ObjectMetadata`），元数据里挂着副本列表（`replicas_`）；同一 key 可有多个副本（replica）——内存副本落在不同机器的 segment（seg，一段注册进池的 DRAM）上；盘副本与 DFS 副本的位置形态见下条与 F7 介质边界
- **副本 = 元数据里的一条记录**（`replica.h::Replica`）：字段 = 位置（内存副本记某 seg 上的 buffer；盘副本记写盘 client 名下的文件路径）+ 状态 + 任务引用计数（refcnt，任务级，F8）——**没有 client_id**（副本没有自己的 client_id 字段（术语条））。所以副本天然有**两个关联**——逻辑上属于 key（它是 key 元数据的一部分），物理上位于 seg（buffer 分配在 seg 上，seg 注册在 client 名下）。后文「副本跟 seg 死活」「按 key 删副本」分别对应这两个关联
- **副本两个状态**：写中（PROCESSING，不可读）与就绪（COMPLETE，可读）
- **存亡两个方向**：key 删（Remove 系）→ 元数据连同副本列表一起删，不管副本在哪（F6 全图①）；key 在、某副本所在 seg/client 死 → 只清那一条记录（F6 全图③）；副本清到一条不剩，key 只剩元数据空壳
- **key 的 client_id（owner）**：每把 key 的元数据里记录 `client_id` = 最后写入它的客户端 UUID（v0.3.11 `master_service.h` 内嵌 struct；main `object_metadata.h:98`，UpsertStart 更新于 `master_service.cpp:6019` @main）。注意三层区分，后文反复用到
  - client_id 是 **key 级**字段：一把 key 一个值，与它有几个副本无关；**用途只是鉴权**——PutEnd 校验「谁 Start 谁 End」（0.3.11 `master_service.cpp:1364/:1482`、main `:5226/:5533`）、`BatchReplicaClear` 限 key 的 client_id 自调（0.3.11 `:937`、main `:4052`）；此外仅随元数据一起被序列化落盘（`SerializeMetadata :5596` @0.3.11，这是元数据字段的必然结果，不算用途）。**它不声明副本归谁**：副本记在哪个 seg 上与它无关，0.3.11 与 main 的 client 死亡清理都不看它（下条与 F6b）
  - **副本自身没有 client_id 字段**：副本的存亡由它**所在的 seg** 决定——副本 buffer 从哪个 seg 分出，就绑那个 seg 所在 client 的 liveness（main `segment_allocator_registration.cpp:37` `bindClientLiveness`；0.3.11 `CleanupStaleHandles` 的清理条件 / main `replica.h::isAffiliatedWith`）：client 死 → seg 被摘 → 挂在死 seg 上的副本记录被清，扫描按 seg 走、不看 key 的 client_id（F7）
  - 清理路径分三种、权限各不同（F6 末尾全图）：整 key 删（Remove 系，**不鉴权**，kvcm 可用）/ 定点清副本（`BatchReplicaClear`，**限 key 的 client_id 自调**，kvcm 调不动）/ 级联清理（client 死亡自动触发）
- **lease（读租约）**
  - 读路径（`GetReplicaList` / `ExistKey`）授予，lease 期内该 key **绝对不可逐**（驱逐硬过滤直接跳过，F8）
  - **新 put 的 key 出生无租约**：`PutEnd` 里 `GrantLease(0, ...)` 把 lease_timeout 设为 now——「the object has no lease at beginning」（`master_service.cpp:1422` 注释 @0.3.11）；第一次被读/被续租才获得保护
  - **只延不缩、无撤销 RPC**（两版本同）：续租只把期限往后推、已发出的租约缩不短（0.3.11 `master_service.h:946`；main `lease.h::Lease::GrantReadLease`）；要提前让 key 可删只能 `Remove(force=true)` 跳过 lease 检查（§4）
- **kvcm 自身 = mooncake client**：client 是库不是独立进程；kvcm 调 copy/move/upsert 必须链接它，构造时自动持有一个 UUID——§2 方案一中「kvcm 自己的 UUID」零额外成本

**实体、位置与归属**（这些词各是什么、存在哪里、归属线分别被谁消费；示例状态：key 由引擎 A 写入——内存副本在 seg A、kvcm copy 出的副本在 seg B、盘副本在 A 的 SSD、DFS 副本在共享 3FS；key 的 client_id = A，copy 出的新副本在 B 手里、key 的 client_id 仍是 A——「两个维度正交」的实例）：

```text
┌─ master 进程（元数据全在内存，不持数据） ────────────────────┐
│ key 元数据 ObjectMetadata                                    │
│ ├─ client_id ＝ 引擎 A（最后写入）                           │
│ ├─ lease / soft pin / hard pin（key 级保护，护全部副本）     │
│ └─ replicas_ 副本列表（副本记录无 client_id 字段）           │
│     ├─ 副本记录①：位置 → seg A 的 buffer                     │
│     ├─ 副本记录②：位置 → seg B 的 buffer                     │
│     ├─ 副本记录③：位置 → A 的 SSD 文件路径                   │
│     └─ 副本记录④：位置 → DFS 路径                            │
└──────────────────────────────────────────────────────────────┘

  ①                                             ②
  ▼                                             ▼
┌─ 引擎 A（机器） ───────────────────────────┐   ┌─ 引擎 B（机器） ───────────────────────────┐
│ 引擎进程（client 库）：client_id（UUID）   │   │ 引擎进程（client 库）：client_id（UUID）   │
│   ▲ 【master 记的 client_id = 本进程】     │   │                                            │
│   │ 挂载 → seg 所在 client                 │   │   │ 挂载 → seg 所在 client                 │
│   ▼                                        │   │   ▼                                        │
│ DRAM：seg A（注册进池的内存）              │   │ DRAM：seg B                                │
│  └─ buffer【①】＝ KV 数据本体（put 产物）  │   │  └─ buffer【②】＝ KV 数据副本              │
│ SSD：盘副本文件【③】                       │   │     （kvcm copy 产物，与 put 同构）        │
└────────────────────────────────────────────┘   └────────────────────────────────────────────┘

┌─ 共享 3FS（仅 main） ────────┐
│ DFS 副本文件【④】            │
└──────────────────────────────┘

副本所在 client（副本数据在谁手里）—— 维度②：级联清理按它走（client 死 → 清在它手里的副本，不看 key 的 client_id）
  ① → 引擎 A（buffer 在 seg A）   ② → 引擎 B（buffer 在 seg B）
  ③ → 引擎 A（写盘时登记）         ④ → 不在任何 client
key 的 client_id ＝ 引擎 A（最后写入者；copy/move 不改）—— 维度①：鉴权按它走（Revoke / BatchReplicaClear 比对）
kvcm 与引擎同为 client（也持自己的 UUID）；本例它不挂 seg，是 copy 的发起者
```

- 读法：框与缩进 = 结构包含（元数据 → 字段 → 副本列表 → 副本记录；seg → buffer）；▼ 箭头 = 内存副本的位置指向（盘 / DFS 副本以编号对应）；▲【】标注与底部归属表 = 归属及其消费方（维度① 鉴权按 key 的 client_id 走 / 维度② 级联清理按副本所在 client 走）。**元数据全在 master 内存；数据本体全在引擎侧介质**（DRAM buffer / SSD 文件 / DFS）——master 不持数据，引擎不持元数据；同一 key 的副本可分布在不同机器（副本②在 B、key 的 client_id 仍是 A）——归属与位置正交。kvcm 与引擎同为 client——它能调 copy/move/Remove（不鉴权），但过不了 client_id 校验（F6），也改不了副本所在 client（副本挂哪台机器由物理位置决定，不由谁发起）

### pin 机制

- **F1 pin 的两种形态**
  - **soft pin** = 限时驱逐保护
    - 到期自动失效，需保活续期才能长期有效
    - 保护不是绝对的：master 驱逐分两轮——第一轮只从无 soft pin 的 key 里挑；凑不够且 `allow_evict_soft_pinned_objects`（默认 true）时，第二轮才逐有 soft pin 的。语义 =「最后才被逐」，不是「不逐」
  - **hard pin** = 不可驱逐（绝对保护，无到期概念）；被 hard pin 的 key 仍可正常读写、upsert
  - 设置方式（per-key，config 随每次写请求携带）
    - 0.3.11：`ReplicateConfig.with_soft_pin / with_hard_pin` 布尔开关（`replica.h:84-85` @0.3.11）；soft pin 时长取全局配置 `default_kv_soft_pin_ttl`
      - 坑：布尔默认 false——upsert 一个已有 pin 的 key 时忘带 true，已有 pin 被清除（F3②）
    - main：soft pin 升级**三态** `SoftPinAction`（`replica.h:64-68`）——`PRESERVE`（=0，**默认值**，不动现状）/ `ENABLE`（开启，可带 `soft_pin_ttl_ms` 单次覆盖，省略用 master 默认 30min、上限 24h，`types.h:86-89`）/ `DISABLE`（清除）——三态修掉了 0.3.11 的布尔坑；无新增 RPC 入口
  - 可达性（关键约束）
    - 新建 key：写入时两种 pin 都可带
    - 已有 key：只能改 soft pin（经 upsert，F3）；hard pin 创建时固化、之后改不了（`master_service.cpp:1738` 注释 @0.3.11）
  - `CreateCopyTask` 不接受写请求配置（两版本同）→ kvcm 的复制路径带不了 pin，pin 必须事后单独加
  - 排除项：`AddReplica`（`master_service.cpp:1426` @0.3.11）
    - 是磁盘副本登记接口，只收 LOCAL_DISK、不带 pin——对「已有 key 事后加 pin」此路不通
    - **两版本都不是独立 RPC**：是 `NotifyOffloadSuccess` 的内部步骤（`master_service.cpp:2735` @0.3.11）
    - 「客户端本地盘存了数据后上报 master 登记」的完整通道 = `MountLocalDiskSegment`（挂盘）+ 写盘 + `NotifyOffloadSuccess`（上报登记）
- **F2 UpsertStart 的三种情形**（`master_service.cpp:1564` @0.3.11）
  - master 按「key 是否存在、尺寸是否一致」分三条路径
    - Case A（key 不存在，或 stale / processing 清理后无 COMPLETE 副本）：按新 key 分配 buffer
    - Case B（存在且尺寸一致）：**原位更新**——复用原有 buffer 地址，不重新分配；pin 相关行为都发生在这条路径（F3）
    - Case C（存在但尺寸不同）：丢弃旧副本、按新尺寸重分配；旧副本进 `discarded_replicas_` 延迟释放（默认 600s），旧 pin 设置保留/合并到新元数据
    - main 的 `UpsertStart`（约 `master_service.cpp:6004`）有更硬的一岔：`has_read_lease` 且存在非内存副本时，直接 `OBJECT_HAS_LEASE`，空写失败。Case C 只在有租约且副本全是内存时：丢掉旧副本再按 `replica_num=1` 重分配，空写中间不写数据。只有 `!has_read_lease` 且尺寸一致才走 Case B 原位更新。**版本核对**：v0.3.11 至 v0.3.13.post1 / v0.3.14-rc1 的 `UpsertStart` 都没有 `has_read_lease`；v0.3.14-pre 起有。尺寸改走 `GET /batch_query_keys`，只去掉 kvcm 自己取尺寸时授上的那次租约；已有租约且副本全是内存时仍会走 Case C，当前未解决
  - 拒绝条件
    - 该 key 的副本正被任务引用（copy/offload 在途，refcnt>0）→ `OBJECT_REPLICA_BUSY`（改写中的 buffer 会破坏在途 RDMA 读；检查是 per-key 的，不影响其他 key）
    - 该 key 有 copy/offload 任务在途 → `OBJECT_HAS_REPLICATION_TASK`
  - 参数校验在分支判断之前：要求副本数等配置合法（`replica_num≥1`）——空写虽不走分配，config 也须填合法值
- **F3 Case B 的四个行为**（`:1698-1737` @0.3.11）
  1. **改写 client_id**：`metadata.client_id = client_id`（右值 = 调用方传入的 UUID）无条件执行——「谁最后写，client_id 就是谁」是 upsert 的固有语义，真实写数据与空写都触发
  2. **设置/清除 soft pin**：按 config 的 `with_soft_pin`——true 且当前无 pin → 授予；false 且当前有 pin → 清除
  3. **hard pin 不动**（F1 可达性）
  4. **副本标为写中**：COMPLETE→PROCESSING，该 key 对所有读者不可见，直到 UpsertEnd 标回——空写的「不可读窗口」来自这里
- **F4 UpsertStart 不验身份**
  - 对调用方 client_id 无任何校验（不要求等于原 client_id、不要求活跃注册，只查参数合法性）
  - 推论：master 不核对调用方是谁。若请求里带的是原 client_id 的 UUID，行为 1 会把 client_id 写回原值，pin 照加。这是「借名」在 master 侧的基础。`MasterClient::UpsertStart` 没有「传入别人的 UUID」这个参数，发出去的是这个 client 自己的 UUID。当前空写因此做不到借名
  - 一个例外条件：upsert 开头 master 顺手做**单 key 惰性清理**（`CleanupStaleHandles`，`:2530`）——只遍历当前这把 key 自己的副本（O(副本数)），把挂在已死客户端 seg 上的副本清掉；若清完无有效副本，请求落入 Case A 新建。所以借名 upsert 要求原 client_id 当时在线（预热场景成立）
- **F5 Revoke = 写中止**
  - `UpsertEnd / UpsertRevoke` 直通 `PutEnd / PutRevoke`（`:1770` 附近 @0.3.11；`PutRevoke` @0.3.13.post1 约 `master_service.cpp:4776-4885`）
  - 用途：PutStart/UpsertStart 分配了 buffer、副本标为写中之后，客户端写失败或放弃 → 调 Revoke 把写中的副本释放掉
  - 约束
    - 校验 client_id：与 key 的 client_id 不符调用 → `ILLEGAL_CLIENT`（只有发起写的人能中止）
    - 只撤写中副本；副本已就绪则拒绝 → `INVALID_WRITE`
  - **Case B 陷阱（真机确认）**：Case B 把唯一 COMPLETE 副本改成 PROCESSING；此时 `PutRevoke` → `EraseReplicas` → 无副本则 `Erase` **整 key**，不是「恢复 COMPLETE」。因此 **id 相同（确认为 Case B）时禁止 Revoke**（含 End 失败）；错地址在 list sanity 就拒、不 Start、不 Revoke。
  - 与 kvcm 的关系（**方案 1 + replica id，当前路径**）：`GetReplicaList` 旧 id 与 `UpsertStart` 返回 id **相同**（Case B）只 `UpsertEnd`，**End 失败也不 Revoke**（防 Erase）；**仅 id 不同**才 `UpsertRevoke`。Start 返回形状不明 → 失败且不 Revoke。进程死在 Start 与 End 之间时，副本留在 PROCESSING。崩溃恢复当前不做

### client_id 字段与级联清理

- **F6 client_id 字段代码上管三件事**（`metadata.client_id` 全库共四处使用）
  1. **写中止权限**：`PutRevoke` / `UpsertRevoke` 校验client_id（`:1364` / `:1482` @0.3.11，F5）
  2. **副本清理权限**：`BatchReplicaClear` 校验请求者 client_id == key 的 client_id（`:937` @0.3.11）——kvcm 的 UUID 对不上，调不动
  3. **upsert 改写**：「谁最后写 client_id 是谁」（F3①）
  - **不管**：copy / move / get / exist——复制与读取路径完全不读 client_id 字段（F7 代码核实）；且 copy 的副本登记走独立 RPC 对 `CopyStart`/`CopyEnd`（不经 Put/Upsert），全程不碰 `client_id`——**copy 后 key 的 client_id 不变**，仍是最后写入的引擎（`master_service.cpp:1849` @0.3.11）；**move 同样不改 client_id**——`MoveStart`（`:2069`）/ `MoveEnd`（`:2160`）/ `CreateMoveTask`（`:5832` @0.3.11）全程不写 `metadata.client_id`，main 版 `MoveStart` 函数体 `client_id =` 赋值 0 处。注意 `MoveEnd` 的 `ILLEGAL_CLIENT` 校验是任务执行者校验（谁 Start 谁 End），不是 client_id 校验
- **清理路径全图**（「清理 API 能不能清到某副本」的完整答案）
  1. **整 key 删**：`Remove` / `BatchRemove` / `RemoveByRegex` / `RemoveAll`——key 元数据连同全部副本一起删（不管副本在哪个 seg）；**不鉴权**，kvcm 可用（§4 release）
  2. **定点清副本**：`BatchReplicaClear(keys, client_id, seg)`（`:913-1010` @0.3.11）——key 的 client_id 所在 client 传自己的 UUID + 任意 seg 名，清自己 key 在该 seg 上的副本；校验「key 的 client_id == 参数 client_id」，kvcm 传自己 UUID 过不了 → kvcm 做不了「只清 A seg 副本、留着 B seg」的定点手术。**不区分副本来源**：put/copy/move 产物同一把 `replicas_` 列表，都在管辖内——写入引擎随时能清掉 kvcm 预热到别机的副本。三道门槛：lease 未过期 → skip（与 Remove 的保险同向）；PROCESSING 副本免清（指定 seg 时不匹配；seg 传空时要求全部 COMPLETE 才动手，防打断在途写）——在途 copy/move 的半成品它碰不了（归 reaper，D5）；seg 传空时不是清副本、是 `Erase()` 删整 key——「client_id 限定 + 带 lease 检查版的 Remove」
  3. **级联清理**：client 死亡 → 其 seg 全摘 → 挂在死 seg 上的副本记录清掉（disk 副本随死 client 清）——按 seg/client 维度扫，**不看 key 的 client_id**；master 自动触发（E5 已闭环，F6b）
- **F6b 级联清理 = 副本所在 client 维度（E5 已闭环）**
  - **结论**（代码核实，0.3.11.post1）：client 过期处理（`master_service.cpp:4930-5015` @0.3.11）= unmount 该 client 全部 seg + `ClearInvalidHandles` 全量扫——清理是**副本级**的（`CleanupStaleHandles :2530`，清一个副本的条件 = `has_invalid_mem_handle() || has_stale_local_disk_client`，即「它的 seg 失效」或「它登记的盘 client 已死」）：内存副本随死 seg 清、disk 副本随死登记 client 清。活 seg 上其他 client 的副本**不动、继续可读**；全库无「按 key 的 client_id 删」路径。真下线风险只剩「副本全在死 client seg 上的 key」整 key 消失
  - **main 侧印证**：main 把副本所在 client 显式化为 `Replica::isAffiliatedWith`（`replica.h:553` @main）——内存副本比 buffer 所在 client、盘副本比登记 client、DFS 副本恒 false（不在任何 client）；client 下线清理（`ProcessClientOffboardingJob`，`:2976` @main）的清理条件只看副本所在 client 这个维度，同样不看 key 的 client_id——「清理走副本所在 client」两版本同
  - **验证**：client 下线只清它 seg 上的副本，远端副本保留；过程见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)。
  - **设计含义**：retain 不需要为「key 的 client_id 下线」兜底——远端副本本就保留，retain 的对手只剩 lease 过期→驱逐（§4）；move 的 retain 价值在「把副本挪到活得久的 seg 上」——副本所在 client 随 move 转移（`MoveStart` 在目标 seg 分新 buffer、`MoveEnd` 删源副本，main `:7010` / `:7196` 起），挪完即脱离将死 seg

### copy / move 机制

- **F7 CreateCopyTask**（`master_service.cpp:5777` @0.3.11）
  - 入参：key + 目标 seg 名列表；**调用方不能指定从哪个副本复制**
  - 源选择：master 从该 key 现有副本所在的 seg 里**随机挑一个**（`:5816`）
  - 执行模型：master 不搬数据，只生成任务记录；任务派给源 seg 所在 client 进程执行——复制要求源 seg 所在 client 在线
  - 校验：key 存在、目标 seg 已挂载可分配
  - kvcm 在 `CreateCopyTask` 之前用 `query_segment` 做客户端预检；分配仍发生在 `CopyStart`；租户配额是另一本账，`ChargeTenantQuota` 在 `AllocateFrom` 之前，预检看不见
- **CreateMoveTask**（key, source, target，`:5845`）
  - 唯一能指定源的路径；语义是**移动**——完成后源副本删除
  - 执行模型与 copy 相同：任务派给源 seg 所在 client 执行（`GetClientIdBySegmentName(source)`），同样要求源在线；失败则源保留
- **CreateDrainJob**（两版本同有：`master_service.cpp:5970` @0.3.11，`ProcessDrainJobs` `:6354` @0.3.11 / `:14434` @main）
  - seg 级批量搬迁：入参 = 一批源 seg 名 + 可选目标 seg 列表 + 并发上限（默认 4，`CreateDrainJobRequest` 字段两版本一字不差）
  - 语义：源 seg 置 DRAINING（仍可读、不再接受新分配，`segment.h:24` 注释 @0.3.11）→ master 后台 job 线程（`JobDispatchThreadFunc` → `ProcessDrainJobs`）周期扫源 seg 上的 key、逐个派搬迁任务 → 排空后 seg 置 DRAINED，可安全下线
  - 与 CreateMoveTask 对比：粒度 = seg 批量 vs key 单发；驱动 = 后台 job 循环调度 vs 即时单任务；**可取消性 = job 有 `CancelDrainJob` / `QueryDrainJob`，task 无取消（P9）**——下线场景白得取消能力
  - 用途：计划下线（§4）
- **副本没有 client_id 字段，生死跟随所在 seg**：copy 到 B 的副本属 B 的 seg——源引擎下线不影响它；目标引擎（B）下线它才随 seg 失效（E5 已闭环证实，F6b）
- **介质边界：copy/move 只在 DRAM seg 之间，接不了 SSD**（两版本一致）
  - disk seg 不在 seg 名字空间：0.3.11 挂盘单独登记在 client 名下（`segment.cpp:133` `MountLocalDiskSegment`，不进 seg 名注册表）；main 改由 `local_ssd_manager_.RegisterClient` 按 client 登记（`master_service.cpp:8407`），同样没有 seg 名——copy/move 的目标校验只认内存 seg 名，**disk 做不了目标**
  - copy 源从「副本的 seg 名」里挑，而 disk 副本没有 seg 名（`get_segment_names`，`replica.h:610` @0.3.11 / `:886` @main，两版本同一实现）——**SSD 副本做不了源**
  - 推论：跨介质迁移只能走池自己的通道——offload（降 SSD）/ promotion（提 DRAM），copy/move 帮不上忙（§3）

### lease 与驱逐

- 易混淆澄清：[lease-pin-eviction.md](lease-pin-eviction.md)
- **F8 驱逐算法的完整过滤与排序**（`BatchEvict`，`master_service.cpp:4467` 起 @0.3.11）
  - 硬过滤（两轮通用，满足任一即跳过）
    - hard pin → 永不候选
    - lease 未过期 → 跳过（lease 期内绝对安全）
    - 副本 refcnt>0（正被任务引用：copy/move/offload/promotion 在途；无读者引用机制，§2 读锁否决条）→ 该副本不可逐（per-副本字段 `get_refcnt()`）
  - **lease 的保护边界**（目标版本）：lease 未过期只挡驱逐和非 force 的 `Remove`（`Remove` 里 `!force && !IsLeaseExpired()` → `OBJECT_HAS_LEASE`）。`Remove(force=true)` 明确绕过 lease；`UpsertStart` 的 Case C 只看 size、不看 lease。**但 Case C 不会立即释放旧 buffer**：旧副本进 `discarded_replicas_`，按 `put_start_release_timeout_sec_` 延迟释放（默认 600s，`types.h::DEFAULT_PUT_START_RELEASE_TIMEOUT`）；新 buffer 随后分配，旧 buffer 仍被 `discarded_replicas_` 持有。**判据是 replica id**（非地址）：Case C 新分配必新 id → 与 list 旧 id 不等 → Revoke。地址复用窗口主要仍是 Case A 类（force remove / stale / lease 过期驱逐后真正释放再分配）；id 递增后该窗口不再误 End。详见 §2「限制、原因与 case」。
  - 第一轮：无 soft pin 的候选；不够且 `allow_evict_soft_pinned_objects_` 时进第二轮：soft pin 候选
  - **两轮排序依据都是 `lease_timeout`（租约到期早晚 ≈ 最近被读时间）**，不是 LRU 计数、也不是 soft pin 剩余 TTL
    - soft pin TTL 的作用仅是「pin 还有效吗」——决定进哪一轮，不作排序依据
    - kvcm 同周期续租的 key 剩余 TTL 趋同，本就无排序区分度
- **F9 一次续租调用同续两个时钟**（`GrantLease`，`master_service.h:938` @0.3.11）
  - `lease_timeout` 续到 `now + default_kv_lease_ttl`；若 key 已有 soft pin，`soft_pin_timeout` 续到 `now + default_kv_soft_pin_ttl`（max 语义，只延不缩）
  - **目标版本差异**：v0.3.13.post1 的 `GrantReadLease` 注释写明 “Soft-pin lifetime is intentionally independent from reads”；续租只续 lease，**不续 soft pin**。soft pin 到期要靠重新空写续期，或改用 `register_keepalive` + `renew_once` 只保护 lease。
  - 配置值（两版本都有默认、均非必填；flag 默认 = 内嵌层 `MasterServiceConfig` 默认 = `types.h` 常量，三处同源）
    - lease TTL：0.3.11 默认 5s（`master.cpp:33`、`types.h:85-86` @0.3.11）→ main 默认 10s（`master.cpp:49`、`types.h:84-85` @main）；测试床显式覆盖为 11s（`start_master.sh:34`）
    - soft pin TTL：两版本默认均 30min（flag 默认 `"1800000"`，`master.cpp:34` @0.3.11 / `:50` @main；`types.h:87-88` @0.3.11 / `:86-87` @main）；上限 24h 为 main 新增（`types.h:88-89` @main，0.3.11 无上限配置）
  - `ExistKey` / `BatchExistKey` 顺带续租（`grant_lease=true`）；`ProbeKey` 不续（纯探测：结果为 true 只说「调用那一刻在」，`master_service.h:268` @main）——kvcm 的续租调用用前者；**`ProbeKey` 为 main 新增、0.3.11 不含**
- **F10 lease 时长是全局读租约，不是 kvcm 私有参数**
  - 调大（如 5min）的连锁反应：任何 key 被读一次 → 窗口内不可逐 → 驱逐候选池缩小；极端（高流量池）候选不足时，压力集中到无 lease 的 key——**新 put 的 key 恰好出生无租约（背景概念），首当其冲**
  - soft pin 的设计意义正是解耦：lease 保持短（驱逐候选充足）+ pin 给少数 key 定向长保护

### UUID 与客户端接口

- **F11 kvcm 拿不到引擎的 client UUID**
  - UUID 在客户端进程构造时随机生成（`client_service.cpp:431`），无法按实例名推算
  - C++ 客户端有公开 `getClientId()`（`client_service.h:80` @main），但 **Python 绑定 0.3.11 与 main 都未暴露**——vLLM 走 Python，读不到自己的 UUID
  - master 的 RPC 没有「key → client_id」查询
    - `GetReplicaList` 返回副本描述符（副本的位置信息），内存副本的只有 seg 名和地址，不含 client_id（`replica.h:240`）
    - master 内部有现成的「seg 名 → client UUID」查询 `GetClientIdBySegmentName`（CreateCopyTask 自己就在用），但没暴露成 RPC
  - kvcm 与引擎之间**没有直接通道**：kvcm 的视野来自 master 的 segment 信息（seg 名 = `IP:rpc_port`，见 [README.md](../demo/README.md)）；「端点 → 实例」的注册方向是 kvcm 注册给索引（summary D4/E13），不是引擎注册给 kvcm
- **F11b 核验通道的版本分工**（main 新增 `GetReplicaListForAdmin` / `BatchGetReplicaListForAdmin`，`master_service.h:424` @main）
  - 与 `GetReplicaList` 返回相同内容，但**零副作用**：不授 lease、不触发 promote、不污染命中统计——正是 kvcm 核验/比对想要的语义（`GetReplicaList` 的授 lease 副作用对核验是污染、对续租才是目的）
  - 分工：续租用 `ExistKey`（F9，要的就是续租）；副本状态核验在 main 用 admin 查询，0.3.11 只能用 `GetReplicaList` 连带副作用
  - kvcm 客户端：`GET /batch_query_keys` 按请求行约 8KB 分批（不含 header），上限未与 master 校准；见 `admin_main.py` 与 [code-architecture.md](code-architecture.md)「三条接入通道」HTTP 节
- **F12 空写的发送通道**
  - master 协议层：`UpsertStart` / `UpsertEnd` 是公开 RPC（`master_service.h:331/:338` @0.3.11）
  - 官方 Python 绑定只有“带数据、一次完成”的 `upsert_tensor`，没有把 `Start` / `End` 拆开的接口
  - kvcm 的空写不是走 Python 绑定，而是单独的 `_empty_pin.so`：
    - wheel 里有 `store.so` 和 `libmooncake_store.so`，`Upsert*` 符号在后者，所以两个都要链；
    - wheel 不带 C++ 头，扩展用本地手写的 `mooncake_pin_api.h` 对齐 ABI；
    - 扩展通过已建的 `Client::master_client_` 调 `UpsertStart` / `UpsertEnd` / `UpsertRevoke`。
  - `get_real_client()` 只是备用方案，当前不用：
    - Python 层拿到的是 `MooncakeStorePyWrapper` 外壳，真正的 C++ `Client` 藏在里面；
    - `get_real_client()` 就是打开外壳取出 C++ client；
    - 只有直接调 `UpsertStart` 失败时才考虑这条路；它要额外包含 `pyclient.h` 并做跨模块类型转换，容易和 Mooncake 版本绑死。
  - `client_id` 归属要说清：
    - Mooncake 会给每个 key 记一个 `client_id`，表示“谁写的/归属谁”；
    - 空写扩展是独立 client，所以写完 key 的 `client_id` 是 **kvcm 的 UUID**，不是原引擎实例的 UUID；
    - 想“借名”用原引擎的 `client_id` 写，当前 API 做不到；当前接受这个副作用（方案一），后续 lease/驱逐/审计要按 Mooncake 对该字段的语义确认。
- **F12b 空写的前提与升级陷阱**（落地时必须对照）
  - **版本前提**：v0.3.13.post1 使用 `SoftPinAction` 三态，**没有** `has_read_lease` 门槛；Case B 只看尺寸
  - **安全前提**：Case B（同尺寸、单 slice、key 存在、无盘副本）；`put_step=1`；soft pin 前 `exists` 持 lease
  - **不保证**：Case C-by-size / Case A、Start/End 中途崩溃、读者短暂不可读、`client_id` 改写、30min 不续期、并发重写
  - **取消**：`SoftPinAction::DISABLE`；或用 keepalive + lease，不依赖空写
  - **升级陷阱**：0.3.14-pre / main 有 `has_read_lease` 门槛——**有租约且全内存时，同尺寸也会走 Case C**，当前的空写路径不可用。升级 mooncake 时必须重新评估 soft pin 方案，不能默认沿用

### F13 main 相对 0.3.11 的能力增量（按「对 kvcm 有什么用」分六组；各处引用统一指向本条）

- 版本归属逐条标注：标「两版本同有」的是查缺补漏时归拢在此的既有机制、非 main 增量；未标注的条目才是 main 新增

- **消费方四分总纲**（读六组前先立框架）：main 的能力补齐分四个消费方向
  - **master 内部自治**：动态副本、热度统计——按访问统计自动调节，不对外
  - **引擎 client**：任务改为自己来取（master 把任务放内存队列、client 定期取）；另有驱逐/容量上报——client 从单纯存取数据变成帮池子干活
  - **控制面/管理面**：Admin 命名查询、DrainJob 三件套两版本同有；main 补齐零副作用查询（`GetReplicaListForAdmin`）、租户配额五件套、DFS 容量管理——**kvcm 的位置**
  - **master 自身 HA**：`RestoreFromStandby`，supervisor 主备
  - 前两层与 kvcm 不冲突：自治层按统计自动调节、kvcm 按业务语义指定目标，分工互补

**① 多模型隔离**（kvcm 按模型管 KV 的底座）
- 每把 key 归属一个**租户**（tenant），main 所有 RPC 都要带租户名——同 key 不同租户是两份数据
- 租户有独立**配额**（能写多少字节）和独立的**驱逐账**（池满时按租户各自算账，水位默认 90%）；落盘也有租户级上限，超限的 key 被强逐**不落盘**
  - 配额管理五件套（main）：`UpsertTenantQuotaPolicy`（设/改）、`DeleteTenantQuotaPolicy`、`GetTenantQuotaSnapshot`、`ListTenantQuotaSnapshots`、`GetTenantQuotaAllocatableCapacityBytes`（池子还剩多少可分配）
  - tenant 在 `Client::Create` 时绑定（默认 `"default"`）——粒度 = client 级：一个引擎跑一个模型版本时，client 级 tenant 天然就是「一模型版本一租户」；单引擎服务多模型需各起 client 各挂 tenant
- 多把 key 可绑成一个**生命周期组**（`group_ids`）：驱逐时整组同进退——kvcm 的「前缀族」在 main 可以整体绑组，不再逐 key 各自为政
- kvcm 用法：一个模型版本 = 一个租户（0.3.11 只能靠 key 名前缀模拟，§4 release）

**② 数据跨引擎存活**（retain 的依据，做法在 §4）
- **清理看副本所在 client，不看 key 的 client_id**（F6b，两版本同）。副本已经在别的活 client 的段上，源引擎下线清不到它——所以把副本搬到 kvcm 自己的段、或登记进 kvcm 自己的盘，就归 kvcm 保
- **DFS 副本**（main）：不挂任何 client。下线清理不删它（`ProcessClientOffboardingJob` 只清内存副本和本机盘副本，`master_service.cpp:2965-2976`）。描述里有 `file_path`，挂同一共享目录的机器按路径读
  - 下线清理不删，不等于一直留着。用量到高水位（默认 0.9）之后，`RunDfsEviction` 才按 LRU 删 lease 已过期、又没有 pin 挡住的 DFS 副本。`eviction_enabled` 默认开。用 DFS 做 retain 时要续租
- **没有「保留身份」这种东西**（两个版本都没有）。`AddReplicaForRetainedClient` 是 master 内部函数：这个 client 还没 `OFFLINE` 时，给它登记一块 `LOCAL_DISK`；`dummy_client.h` 的 `kRetained` 是外部内存的引用计数。两者都不是注册接口
- **`#2991` 是重连窗口，不是保留机制**。它给每个 client 一条 `ACTIVE → SUSPECTED → OFFLINE` 的状态机（默认 10 秒 + 20 秒）。同一个 `client_id` 在变成 `OFFLINE` 之前 `Ping` 或重新挂盘，登记还在。但字节仍在原进程的地址和原传输端点上——`Ping` 本身不搬字节，要真接回来得靠 §4 的做法（引擎消失前 copy/move 搬走、或用旧 id 接管盘上数据）

**③ 下线与运维**
- `UnmountLocalDiskSegment`（main 新增——0.3.11 挂了本地盘就摘不掉）：引擎死前主动摘掉盘的登记（效果等同死后被清，但更干净可控）
- `RemoveAll` 改异步（main）：master 置个标志，各 client 轮询到（`PollRemoveAll`）后各自清盘——全池清空不再是同步调用
- `EvictDiskReplica` / `BatchEvictDiskReplica`（两版本同有）：client 盘副本被逐后向 master **上报**、清元数据（通知型，不是「命令 master 驱逐」）。鉴权分介质：
  - `LOCAL_DISK`：限盘副本登记 client（descriptor 的 client_id 须匹配，`master_service.cpp:6336-6346` @main）
  - `DISK`（DFS 副本）：不验 client_id——kvcm 调用可清 DFS 副本
    - 机制事实登记；语义是「驱逐上报」，拿它当主动删除属于误用，release 不走这条路（§4）

**④ 查询与核验**（kvcm 的台账/比对工具）
- `GetReplicaListForAdmin`：查副本状态但**零副作用**（不续租、不触发 promote、不计命中统计）——核验专用（F11b）
- `GetAllKeys` / `GetReplicaListByRegex`：全量/模式列举 key——台账比对重建用
- `ProbeKey`：纯探测在不在，不续租（F9）；实现确认也不喂命中统计（`ExistKeyImpl(grant_lease=false)` 不触发 promote 计数与动态副本观测）——main 下最轻的存在性核验
- 副本位置一跳到位、无需额外查询：`GetReplicaList` 的副本 descriptor 自带 `transport_endpoint_`（内存副本 `AllocatedBuffer::Descriptor`，`allocator.h`；盘副本 `LocalDiskDescriptor` 还外加 `client_id`——descriptor 是 RPC 视图，这个 client_id 是盘副本所在 client 的对外可见形式；与「`Replica` 记录本身不存 client_id」（背景概念）不矛盾）。`BatchQueryIp`（client_id → IP，两版本同有）对 kvcm 仅边角用途：已登记引擎 UUID 重连后查当前地址——注意它答的是「client 在哪」，答不了「key 的 client_id 是谁」（client_id = 最后写入的引擎，copy/move 后都不变（F6「不管」条）；key→client_id 无查询接口，F13⑥，台账只能写入时自登）
- `GetStorageUsageSnapshot`（main）：分层容量快照——demote 触发条件「DRAM 压力」的数据源
- 台账失效通知增强（main）：KV 事件流（ZMQ，stored/removed/cleared，D1 F14）的 removed/cleared 事件可让台账条目立即失效，不必等下轮全量比对；stored 不含 seg/位置（D1 F14 已析），代替不了比对——索引面用途归 D1，kvcm 台账只借失效通知

**⑤ 任务机制变化**
- offload / promotion 任务两版本都是**引擎来取**：master 把任务放进引擎的盘任务队列（mailbox），引擎的 store worker 心跳来取执行（`OffloadObjectHeartbeat` / `PromotionObjectHeartbeat`，两版本同有——0.3.11 实现确认从 `promotion_objects` 队列取任务，`master_service.cpp:2920` @0.3.11）；`PromotionAllocStart`（引擎主动开口要）两版本同有
- **offload 取消不对外**：`CancelQueuedOffloadTask` 是 master 内部方法（RPC 层未注册；唯一调用点 = `UpsertStart` 接管 key 时清掉还在排队的 offload，`master_service.cpp:5892` @main）——kvcm 没有取消 offload 任务的入口
- **copy/move 任务仍无取消**（两版本同，P9）
- `SubmitReplicaActionProposal`：master **内部**动态副本机制（热 key 自动加 DRAM 副本）
  - 全链路：
    1. `GetReplicaList` 观测点——与 promote 观测并排（`master_service.cpp:4441` @main），**一次调用同时给两个机制计数**
    2. 滑窗计数——窗口内命中 ≥ `ceil(QPS 阈值 × 窗长)` 时，恰好到线那次入队
    3. 三种模式：`kOff`（默认）/ `kObserve`（只打日志）/ `kEnforce`
    4. 准入线程批量提交 proposal
    5. 校验链：lease 幂等 + 冷却 + version_epoch 乐观锁
    6. 落 `REPLICA_COPY` 任务，派源 seg 所在 client 执行
  - **不对外暴露**：`rpc_service.h` 未注册、`master_client` 无
  - 动作类型只有 `ADD`（`rpc_types.h:17-19` @main），**不能用来降层**
  - **kvcm 能触发、但结果不满足 copy 语义**
    - 能触发：反复调 `GetReplicaList` 使滑窗计数过线，master 即自动加副本（与 promote 同一种触发做法）
    - 不满足语义：目标 seg 由 master 自选（异机优先 → 最空优先 → 稳定哈希决胜，`SelectDynamicReplicaPlan:9511` @main），kvcm 指定不了（`preferred_target_segment` 字段只是预留，且 proposal RPC 不对外）
    - 结论：预热要的是「放到指定引擎」，这条路只适合「不加区分给热 key 加一份」的池级自动调节场景，且要求 master 配 `kEnforce` + 副本数未达上限
  - 「无 per-key 立即降层 RPC」的结论两版本成立

**⑥ main 仍没有的**（别去找了）
- per-key 立即降层 RPC、copy/move 任务取消、官方 Python 绑定里拆开的空写接口、key→client_id 查询。kvcm 的空写不靠给官方绑定打补丁，见 F12

## §1 操作集框架

- **本节与专节的分工**：本节是八项操作的公共面（语义界定、分工、完成信号、业界对照、能力边界、操作图解）；专节只给需要方案取舍或缺口分析的操作——§2 pin（soft 空写；`pin(HARD)` 拒绝；client_id 用方案一）、§3 demote/promote（组合路径 + 真功能缺口）、§4 retain/release（多机制组合）。copy / move / keepalive 不设专节：单 RPC 操作、无候选分歧，机制在事实基线（F7 / F9）、语义分工在本节、缺口在能力边界表——三处合读即全覆盖
- **操作集八项**：copy / move / keepalive / pin / demote / promote / retain / remove
  - keepalive 在 L3 拆成三个方法：`register_keepalive` / `unregister_keepalive` 管理 Ledger 登记，`renew_once` 执行一次续租；周期续租由 `KeepaliveLoop` 调 `renew_once`，不再有一个既登记又续租的 `keepalive()`
  - 按性质分三类
    - **原子动作**：copy / move / keepalive / demote / promote / remove——原子指**语义**：一个操作一个效果、无中间态对外。实现上 copy/move/remove 各对应单 RPC；keepalive 是登记 + 续租两个动作；demote 是组合动作；L3 promote 只触发 N 次访问（不带 target），完成由 PromoteFlow（无/有 target 两种，§3）
    - **元数据标记**：pin 的 soft 是设一次标记。`pin(HARD)` 拒绝；hard 级不通过 pin，要 lease 保护用显式 `register_keepalive()`（§2）
    - **目的型**：retain——「源引擎下线后副本还在」是目的不是机制。做法是死前把副本搬到别的 client 名下（move/copy 到活 seg，或搬进 kvcm 自己的段再落盘），或用旧 `client_id` 接管盘上数据，或写成 DFS 副本（§4）。降到源引擎自己的盘、pin、keepalive 都不改变副本所在 client
  - 复合流程由原子操作编排而成（策略层组合），不写成一体状态机
  - 理由：kvcm 定位是通用 KV 管理控制面，不只是为预热一个场景服务

| 复合流程 | 编排 |
|---|---|
| prefetch（预热） | copy + 核验 + `register_keepalive` 登记（READY 后由 `KeepaliveLoop` 调 `renew_once` 防驱逐） |
| 会话结束降层 | demote（自己先 `unregister_keepalive`，再等满一个 lease TTL，然后确认盘副本；§3） |
| 下线迁移 | copy + remove（或 move 一步完成） |

- **操作完成信号**：copy/move 查 `QueryTask` 再核验副本；promote：L3 只触发；`PromoteFlow` 不传 target 时轮询到每 key ≥1 memory，传 target 时可能再 copy 落到该实例；copy/move 走 `GET /batch_query_keys`，promote/`check_promote` 走 `GetReplicaList`（该查询授 lease、累计命中，不是零副作用）
- **READY** 是完成信号里特指「可以把请求调度过来」的那一类
  - 含义：目标实例的 DRAM 副本已写好、kvcm 核验通过后，上报 Router（D1 §4）
  - 有 READY（3 个）：**copy（预热）、move、promote**
    - 共同点：做完之后，某个实例新具备了「请求发过来就能直接用本机 KV」的条件
    - 核验方式：copy / move 查 `QueryTask` + `GET /batch_query_keys` → `TaskStatus.READY`。promote：L3 只触发、无 TaskHandle；`PromoteResult.ready`。不传 target：任意 memory + 反查持有方可空。传 `target`：`check_promote(target)`（已在 / copy / 先提回再 copy；copy 后再核验；`QueryError` 当未就绪）。intent 经 TaskEngine 一律走带 target 的 PromoteFlow
    - move 多一件事：源副本被删，要同步通知索引「源实例不再有这份 KV」
  - 无 READY（4 个）：register_keepalive / unregister_keepalive / renew_once / pin / demote / remove
    - keepalive / pin：不动数据，登记或 RPC 返回即完成，记台账即可
    - demote：完成信号 = 「盘副本在册」，只记台账——降层后请求本来就不能直接发过去，没有「可调度」可上报
    - release：语义相反——不是「可以发过去」，而是「别再发过来」：清台账 + 同步索引删除
  - **retain 不固定**：它的 READY 跟着做法走（§4）
    - 用 copy / move 搬某个实例：那台实例的 DRAM 上有了这份副本，按 copy / move 的规则上报 READY，Router 可以据此切流、把源实例下线
    - 用 kvcm 自己的段盘、用旧 `client_id` 接管、或 DFS：副本不落在某个引擎实例的 DRAM 上，没有「哪台可以接请求」，不上报 READY，完成信号是副本查询能确认在册

- copy 与 move 的分工
  - **copy 保副本数**：新增副本，源由 master 随机选（F7）
  - **move 减副本数/搬迁**：`source` 必填，指定源→目标，完成后源删（F7）
  - 用途：下线迁移、副本归拢用 move

**copy 完成后的静态全景**（key / client_id / seg / buffer 各在哪）：

```text
┌───────────── master（独立进程，可能在任何一台机器）──────────────┐
│                                                                  │
│   key: "K1"                                                      │
│     ├─ client_id = A        ←元数据字段，登记在 master 这一级    │
│     ├─ lease / pin 等元数据                                      │
│     ├─ 副本[0] ── 指向 ──→ seg_A 上的 buffer#1                   │
│     └─ 副本[1] ── 指向 ──→ seg_B 上的 buffer#2                   │
│                                                                  │
│   （master 只存「指针」，不存数据本体）                          │
└──────────────────────────────────────────────────────────────────┘
               │ 指向 seg_A                  │ 指向 seg_B
               ▼                            ▼
┌── A 机器 ─────────────────────┐   ┌── B 机器 ─────────────────────┐
│                               │   │                               │
│  seg_A ←A 启动时向 master 注册│   │  seg_B ←B 启动时向 master 注册│
│    └─ buffer#1                │   │    └─ buffer#2                │
│       （K1 数据本体）         │   │       （K1 数据副本）         │
│       所在 client：A          │   │       所在 client：B          │
│                               │   │                               │
└───────────────────────────────┘   └───────────────────────────────┘
```

- 四样东西各在哪：**key** 是 master 元数据里的一条记录（名字+指针），不落任何机器；**client_id** 是这条记录里的一个字段，只在 master 手里；**seg** 是各机器注册进池的内存区域；**buffer** 是 seg 里切出来的块，数据本体所在（盘副本 / DFS 副本形态见背景节「实体、位置与归属」图）
- 关键：**client_id 与副本所在 client 是两层、互不相干**（背景节术语条「两个维度正交」）。copy/move 后 `client_id` 不变（写入者字段，仅 PutEnd 校验 / `BatchReplicaClear` 权限用，清理不看它——F6）；副本生死只看 buffer 所在 seg 的所在 client（F6b）
- copy 与 move 的唯一区别：copy 后源、目标各留一份（副本数 +1）；move 完源副本删除（副本数不变），落位逻辑相同

**move 完成后的静态全景**（承接上图：kvcm 调 `CreateMoveTask(K1, source=seg_B, target=seg_C)` 之后）：

```text
┌─ master（元数据） ───────────────────────────────┐
│ key: "K1"                                        │
│  ├─ client_id = A ← move 不改（F6）              │
│  ├─ lease / pin                                  │
│  ├─ 副本[0] ──→ seg_A buffer#1（不动）           │
│  └─ 副本[1] ──→ seg_C buffer#3（位置改写）       │
└──────────────────────────────────────────────────┘

 ①                          ✕（源已删）                                      ②
 ▼                                                                           ▼
┌─ A 机器 ─────────────┐   ┌─ B 机器 ─────────────┐   ┌─ C 机器 ─────────────┐
│ seg_A                │   │ seg_B                │   │ seg_C                │
│  └─ buffer#1         │   │   buffer#2 已释放    │   │  └─ buffer#3         │
│     K1 数据本体【①】 │   │   ——MoveEnd 删源     │   │     K1 数据副本【②】 │
│ 所在 client：A       │   │ （不再持 K1 副本）   │   │ 所在 client：C       │
└──────────────────────┘   └──────────────────────┘   └──────────────────────┘
```

- 净效果 = 搬迁：副本[1] 还是那一条记录，位置从 seg_B 改写为 seg_C；源 buffer#2 由 `MoveEnd` 释放——副本总数不变（copy 是 +1）
- 不变的两样：`client_id = A`（move 全程不写client_id 字段，F6「不管」条）；副本[0] 不动（move 显式指定源，F7）
- 所在 client 随数据走：buffer#3 从 seg_C 分出 → 副本落到 C 手里，B 与 K1 再无关系——retain 主路径「move 到活 seg」（§4）靠它让副本脱离将死引擎；`MoveStart` 先在 seg_C 分新 buffer（写中态归任务）、`MoveEnd` 才删源，中途失败源保留（F7）
- **防驱逐相关操作的语义界定**（keepalive / pin / retain 的区别）
  - **keepalive**（动作）：`register_keepalive` 登记 + `KeepaliveLoop` 调 `renew_once` 周期续租（F9）——窗口 = lease_ttl、轻、高频；kvcm 断线，lease 过期即失效。**lease 是 key 级，保这个 key 的所有副本**；target / seg 不参与保活，不能只保护某个 target 的副本
  - **pin**：soft = 空写设标记（驱逐排最后 + TTL 窗口）。`pin(HARD)` 拒绝；hard 级不设置 hard pin 位，要 lease 保护用显式 `register_keepalive()`；标记创建时固化
  - **retain**（目的，不是机制）：源引擎下线后副本还在。已经在别的活 client 上的副本本来就留着（F6b）。还只在将死 client 上的副本，要在它死前搬走（§4）。lease 过期被驱逐是另一件事，靠 keepalive / pin，不靠换 client
  - 给哪些 key 续租、何时开始、周期多少 = **kvcm 策略层逻辑**（保活注册表驱动），不是原子操作语义的一部分
- **状态记录四类**（按可丢性分级）
  1. **任务状态机**（可丢）：在途任务进度；丢了可重发——master 侧操作幂等（重复 copy 同 key 同目标不产生重复副本）
  2. **保活注册表**（不可丢）：哪些 key 在保活循环里；丢了就停止保活，等效提前释放
  3. **副本台账**（半可丢）：「前缀 × 目标实例」分布；丢了可从 master 查询重建，代价一轮全量比对
  4. **会话绑定**（不可丢）：key 与会话的归属；丢了不知何时停保活——保活永不停 = 事实永久 pin
- **部署形态**
  - kvcm 单实例跟随 mooncake master：master 单实例则 kvcm 单实例；master 将来多实例时再议 kvcm 的 HA 与共享存储
  - 状态存 **sqlite**（零新组件；上 HA 时再换 Redis/etcd）

### 参考实现对照（八项操作逐项）

| kvcm 操作 | 业界对应 | 异同 |
|---|---|---|
| copy | LMCache `P2PL2Adapter` 跨实例直传 + coordinator 的 prefetch/pin/delete（`lmcache/v1/mp_coordinator`，当前无 move）；KVCR hint 驱动 P2P（**目的地发起**，源侧 `claim/pin` 配合）；llm-d P2P（索引只作 hint、握手兜底）；HiCache `prefetch_from_storage`（L3→L2→L1，三策略终止）；mooncake 动态副本（main 内部机制，热度驱动自动加副本） | 命令面与数据面分离是各家共同形态。kvcm 的 `CreateCopyTask` 是 master 指派源端执行；LMCache coordinator 只做 prefetch/pin/delete，P2P 由请求侧 MP server 发起远端读，不是同一类集中式 copy。KVCR/llm-d 的「目的地发起」依赖派生索引 + 握手，kvcm 有 master 权威视图，集中式成立。mooncake 动态副本 kvcm 能触发不能指定目标（反复调 `GetReplicaList`，同一种做法，F13⑤）——只适合池级自动调节，不满足预热「指定目标」语义 |
| move | LMCache coordinator 当前无 `move`（roadmap 才有 promote/demote/move/duplicate）；KVCR `deliver`（纯搬运层模式） | move 作控制面原语只在少数系统存在；`CreateMoveTask` 指定源、删源，语义一致 |
| keepalive | LMCache coordinator 无 lease/keepalive（pin 是 L2 驱逐计数，不是续租）；FlexKV lease「保证传输期间块有效」；llm-d 推测索引 TTL 2s（`defaultSpeculativeTTL`，代码注释自承是经验值） | 周期续租在多家存在；llm-d 的「TTL 是经验值」提示 lease_ttl 须真机校准（F10 已记） |
| pin | LMCache coordinator `pin`/`unpin`（L2 驱逐计划计数，`FleetEvictionController`）；KVCR `claim/pin`/`release_pin`（**传输窗口专用**，`FETCHABLE` 须等 pin 成功才确定）；TensorCast `pinned` policy（必须驻留 + 溢出**拒绝写入**）；HiCache `lock_ref`（`protected_size_` vs `evictable_size_`，dec 到 0 ≠ 释放、仍可命中） | mooncake 三件套（lease/soft/hard）比多数系统细。差异：TensorCast `pinned` 溢出拒绝写入，mooncake hard pin 无此语义（创建时固化、之后改不了，F1）；KVCR 的传输窗口 pin 在 mooncake 由「copy 任务在途拒 upsert」覆盖（F2） |
| demote | §3 专节（FlexKV/LMCache/UCM/KVBM/MemCache 对照 + HiCache 写穿/写回） | —— |
| promote | HiCache `load_back`（L2→L1 提回）；FlexKV SSD→GPU 的 H2D 回填；KVCR `fetch`；mooncake `promotion_on_hit`（命中达阈值自动提回） | 被动提升（读命中驱动）是各家主路径；kvcm 另有主动两条：反复调 `GetReplicaList` 至命中计数过线触发 / 读删写自搬（§3） |
| retain | KVCR-Guard（**旁挂进程持池** + fencing 隔离失效者 + backup KVCR 接管，引擎崩溃后缓存仍可供远端读）；TensorCast 所有权二分（System-Owned vs **Caller-Leased**：KV 是调用者租借）；LMCache MP server（引擎崩时 L1 与持久 L2 均保留，无 fate-sharing；MP server 重启后仅持久 L2 保留，无 retain 命令）；FlexKV REMOTE | 「副本归引擎外实体」是多家共同选择。kvcm 三条路：搬到别的活 seg；自己当那个「引擎外实体」（挂段挂盘把副本收进名下）；DFS 副本。没有保留身份注册。TensorCast Caller-Leased 对应 kvcm 的定位：kvcm 对引擎 KV 是**租借管理权**（只加保护，不没收读写）。KVCR 的 fencing（防「死而复活」：旧实例断线又回来、拿旧身份继续发号施令时把它挡在门外，常用任期号/令牌实现）在 kvcm 不需要——kvcm 对池没有需要排他防护的权限：client_id 管辖的 API 只有 Revoke / BatchReplicaClear（F6），kvcm 本就不是 key 的 client_id |
| remove | LMCache coordinator `POST /cache/delete`（转发至 MP server `DELETE /cache/objects`）与 MP server `POST /cache/clear`（仅 L1）；SGLang 分层放弃（`block-lifecycle.md`）：无 L3 时 `evict` 删叶 = 彻底；**有 L3 时引擎永不主动放弃**——删除下放 L3 后端独立 LRU/TTL，引擎看不到 | SGLang 的「释放 = 逐层剥离」（L1 摘节点降层 → L2 摘除 → L3 后端自决）对应 kvcm 三级（软释放 / demote / remove）。「L3 删除引擎不可见」提醒：kvcm remove 后索引侧条目需同步清（D1 已知：池副本删除事件通道缺失） |

- **总观察**
  1. LMCache 的 L2 adapter + coordinator 动作集与 kvcm 八项近一一对应——操作集合理性的直接证据
  2. TensorCast policy 预设（`cache/durable/ha/cold/warm/pinned`，`tensorcast/api/_config.py::StorePolicyProfile`）是声明式放置契约：kvcm 的操作可视为给 key 改 policy（demote≈`cold`、pin≈`pinned`、默认≈`cache`）；API 形态（声明式 policy vs 命令式操作）留待 E11 协议设计时参考
  3. SGLang「释放是逐层剥离不是单动作」——kvcm 软释放/demote/remove 三级粒度与之相同

### 操作集完备性审计（双向对照）

- **别人有、kvcm 没有的**

| 操作 | 出处 | 评估 |
|---|---|---|
| **prefetch 终止/取消** | HiCache `can_terminate_prefetch` / `mark_terminate`（三策略：best_effort / wait_complete / timeout） | **真缺口**：请求改道 / 源消失时在途 copy 白白占用带宽、只能等它自己结束；**copy/move 任务两版本都无取消 RPC**（main 只有 `CancelQueuedOffloadTask` 能取消 offload 任务、且镜像被取走即失败，F13）——补法：池侧扩展（改 mooncake）或「弃置 + 事后清副本」（kvcm 侧可做的弱版）。已登记 summary P9 |
| compress（KV 压缩） | LMCache serde 层（MP 侧 `distributed/serde/` 的 `fp8` / `turboquant`）——压缩在 serde，不在命令面；`aesgcm` 是加密，不算压缩 | 远期能力，当前不补 |
| health / 状态重建 | LMCache coordinator 提供 `/healthz` / `/metrics` / `/status`；状态可通过目录 checkpoint + 事件重放重建。这不是 `full_sync` 命令，是运维面能力 | 半缺口：状态记录③有「全量比对重建台账」概念但未操作化——应列为运维操作 |
| 在途状态查询 | KVCR `query` 四态（HIT / **FETCHING** / FETCHABLE / MISS） | 半缺口：kvcm 有 `QueryTask`（任务视角）+ exist（在/不在），缺 KVCR 那种 **key 视角**四态；「预热中」状态存于 sqlite 任务状态机，是否暴露给索引归 D4 接口设计 |

- **kvcm 有、别人不做的**

| 操作 | 别人为什么不做 | kvcm 为什么要 |
|---|---|---|
| pin 显式标记 | UCM/FlexKV 交给后端 LRU/TTL；SGLang 有 L3 时引擎**永不主动放弃**（删除下放后端容量管理） | 预热副本**没有读者**，「读即续租」保不住——预热场景特有 |
| keepalive 独立保活 | 多数系统靠读路径被动续租，无控制面保活 | 同上（LMCache MP server 的 `touch_cached_keys` 只随 lookup 更新热度，不是独立保活） |
| move 显式搬迁 | FlexKV/UCM/HiCache 层间移动是驱逐/prefetch 的副作用，无显式 move；LMCache coordinator 当前也无 move（roadmap 才有） | 下线迁移/副本归拢要确定性搬迁；当前只有 KVCR `deliver` 等少数路径 |
| retain key 的 client_id 下线存续 | 引擎插件层（FlexKV/UCM/HiCache L1L2）引擎死缓存失效拉倒；KVCR-Guard/LMCache MP server 才做 | kvcm 是独立控制面：预热投入要跨实例存亡保住 |

- **审计结论**：不做 pin/keepalive/retain 的系统，共同点是有读者替它们保活、或引擎死了认栽——kvcm 的预热副本恰好「无读者 + 要跨实例存亡」，这三样是定位需要，不是冗余。**唯一真缺口 = prefetch 终止**（summary P9）

### kvcm 能力边界（功能视角分级）

判据是**功能目标能否用现有原语组合达成**，不是有没有专用 RPC。与上节审计的关系：审计对照「别人有、kvcm 没有」，本节按功能视角给 kvcm 自身能力定级——真被动 2 条（含审计识别的 P9，另加 §3 的确定性 demote），组合可达 7 条。

**无法操作，只能被动（真功能缺口，归池侧扩展）**

| 功能 | 卡点 | kvcm 现状手段 |
|---|---|---|
| 写回模式确定性 demote（含「只清 DRAM 副本、留盘副本」） | 无 per-key 降层 RPC（两版本同）+ `BatchReplicaClear` 限 key 的 client_id（F6②） | 停保活并等满一个 lease TTL 后查盘副本；池不满仍失败。不读数据落盘，不调 `MountLocalDiskSegment`。远期：kvcm 自己挂 SSD + 上报登记（§3） |
| 在途 copy/move 任务取消（止损） | 无任务取消 RPC（两版本同，P9） | 弃置 + 事后清副本——止不住在途带宽，只清结果 |

**功能对齐，组合实现（mooncake 无直接可用接口）**

| 功能 | 组合路径 | 代价 / 延迟 |
|---|---|---|
| promote | 反复调 `GetReplicaList` 至命中计数过线触发 / 读删写自搬（§3） | 触发要 DRAM 不紧张才批；自搬数据过本地 |
| hard 级 lease 保护的取消（显式 `unregister_keepalive()`） | 停续租，等满一个 lease TTL（§2） | 没有马上撤销 lease 的调用。读删写代价太大，不做 |
| lease 撤销（软释放） | 停续租，等满一个 lease TTL（§4） | 不查剩余租约。时长 = master 的 `default_kv_lease_ttl`，kvcm 不改这个值 |
| 指定源 copy | `CreateMoveTask`（要保源则 move 完再 copy 回，F7） | 绕一步 |
| 死引擎副本清理 | `Remove` / `RemoveByRegex`（不鉴权，§4） | 比等心跳扫描快 |
| 给新 put 腾 DRAM | `Remove` 冷 key | —— |
| 冷热观测 | kvcm 自建台账（sqlite，§3） | 不依赖池的 CountMinSketch（不对外） |

### 操作图解

统一布局（各操作图复用这套角色，只画涉及的部分）：

```mermaid
flowchart TD
    subgraph EA["引擎 A"]
        HBM_A["HBM<br/>GPU 工作集（操作不直接碰）"]
        DRAM_A["DRAM seg（池内）"]
        SSD_A["SSD 本机盘（池内）"]
    end
    subgraph EB["引擎 B"]
        HBM_B["HBM<br/>GPU 工作集"]
        DRAM_B["DRAM seg（池内）"]
        SSD_B["SSD 本机盘（池内）"]
    end
    M["mooncake master<br/>元数据权威 · 任务派发"]
    K["kvcm<br/>KV 调度控制面"]
    R["Router<br/>请求调度"]
    DFS[("DFS 共享 3FS<br/>仅 main")]

    M <--> EA
    M <--> EB
    K <--> M
    R <--> K
    R --> EA
    R --> EB
    EA <--> DFS
    EB <--> DFS
```

- 连线语义：master↔引擎 = RPC + RDMA（任务派发与数据面）；Router→引擎 = 推理请求；Router↔kvcm = READY/会话线索/摘流；kvcm↔master = 全部 KV 操作指令。**kvcm 与引擎之间没有直连**（F11）
- HBM 标「不直接碰」：八项操作都作用于**池内副本**（DRAM/SSD/DFS）；HBM 工作集由引擎自己的读写路径加载，不在 kvcm 操作面
- 图例：①-⑨ 均为时序图——`->>` 调用/数据流向；`-->>` 响应/知会；`--x` 断线（心跳停）；`loop` 周期循环；`rect` 底色区分并列方案（各图题注明）；消息箭头标签即数据流内容时（如「RDMA：A.DRAM → B.DRAM」）表示 KV 本体流动，其余为控制指令

**① copy（预热核心；时序）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant M as master
    participant A as 引擎 A（源，master 随机选）
    participant B as 引擎 B（目标）
    participant R as Router

    K->>M: ① CreateCopyTask(key, [B.seg])
    M->>A: ② 派任务给源 seg 所在 client（随机选源，F7）
    A->>B: ③ RDMA：A.DRAM → B.DRAM
    A->>M: ④ CopyEnd
    K->>M: ⑤ QueryTask + GET /batch_query_keys 核验
    K-->>R: ⑥ READY（上报调度，D1 §4）
```

- main 内部机制（不对外 RPC，F13⑤）：`SubmitReplicaActionProposal`——master 看热度自动加副本（动作仅 ADD）+ lease 幂等，终点同为 REPLICA_COPY 任务——kvcm 用不了
- 缺口：copy 任务无取消 RPC（两版本同，P9）——请求改道/源消失只能弃置 + 事后清副本（弱版）

**② move（下线迁移/副本归拢；两形态时序：绿 = 单 key、蓝 = seg 级批量）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant M as master
    participant A as 引擎 A（源）
    participant B as 引擎 B（目标）

    rect rgb(223, 242, 223)
    Note over K,B: 单 key 搬迁：CreateMoveTask（唯一能指定源的路径，F7）
    K->>M: ① CreateMoveTask(key, A.seg→B.seg)
    M->>A: ② 派任务给源 seg 所在 client
    A->>B: ③ RDMA：A.DRAM → B.DRAM
    A->>M: ④ MoveEnd
    Note over M: 源副本随任务完成删除（失败则源保留）
    K->>M: ⑤ QueryTask + GET /batch_query_keys 核验
    end

    rect rgb(222, 235, 247)
    Note over K,B: seg 级批量搬迁：CreateDrainJob（两版本同有，F7）
    K->>M: ① CreateDrainJob(源 seg 列表, 可选目标, 并发上限默认 4)
    Note over M: 源 seg 置 DRAINING（仍可读、不再接受新分配）
    loop 后台 job 周期扫描源 seg
        M->>A: 逐 key 派搬迁任务
        A->>B: RDMA 搬走
    end
    Note over M: 排空 → seg 置 DRAINED，可安全下线
    K->>M: ② CancelDrainJob / QueryDrainJob（job 级可取消）
    end
```

- 缺口：copy/move 的单个任务无取消 RPC（两版本同，P9）——下线场景用 DrainJob 白得 job 级取消；`SubmitReplicaActionProposal` 不做 move（动作仅 ADD，F13⑤）

**③ keepalive（register_keepalive 登记 + renew_once 周期续租，无数据流）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant R as 保活注册表（kvcm 内，不可丢）
    participant M as master

    Note over K: prefetch READY（⑨）后
    K->>R: register_keepalive（含归属会话、周期）
    loop 每周期（< lease_ttl，测试床 11s）
        K->>R: KeepaliveLoop 遍历在保活的 key
        K->>M: renew_once → ExistKey / BatchExistKey（grant_lease=true）
        Note over M: lease_timeout 续期（有 soft pin 的一并续，F9）
    end
    Note over K: 会话结束 / 软释放（§4，router 线索）
    K->>R: unregister_keepalive
    Note over K,M: 停续租 → lease 到期失效 → 驱逐兜底
```

- 读路径 `GetReplicaList` 也授 lease——kvcm 的续租不用它（F11b 分工）；`ProbeKey` 不续租（纯探测，仅 main）

**④ pin（三方案时序，rect 底色区分：蓝 = soft pin、绿 = hard 级 lease 保护（显式 keepalive）、橙 = 读删写（不做），§2）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant M as master
    participant A as 引擎 A（副本所在）

    rect rgb(222, 235, 247)
    Note over K,M: soft pin：空写 + replica id（驱逐排最后）
    K->>M: S1 GET /batch_query_keys（盘守卫 + size/address）
    K->>M: S2 GetReplicaList（旧 id + 授 lease）
    K->>M: S3 UpsertStart(key, 原尺寸, SoftPinAction)
    Note over M: 副本标写中，key 不可读（毫秒级，F3④）
    Note over K,M: id 同 → UpsertEnd；id 异 → UpsertRevoke；形状不明不 Revoke
    K->>M: S4 UpsertEnd（不写数据；仅 id 相同时）
    Note over M: soft pin 置位 ✓
    Note over K,M: 取消：SoftPinAction::DISABLE 或等 TTL<br/>0.3.11/0.3.12 通道 NO
    end

    rect rgb(223, 242, 223)
    Note over K,M: hard 级 lease 保护（显式 keepalive；pin(HARD) 拒绝）：登记保活，不设置 hard pin 位<br/>lease 时长是 master 的 default_kv_lease_ttl，kvcm 不改这个配置
    loop 每周期（< lease_ttl）
        K->>M: L1 ExistKey / BatchExistKey（grant_lease=true）
        Note over M: lease_timeout 续期（有 soft pin 一并续，F9）
    end
    Note over K,M: 取消：停续租，等满一个 lease TTL（无立即撤销 lease RPC，不查剩余租约）
    end

    rect rgb(255, 235, 214)
    Note over K,A: hard ②：读删写。代价太大，不做
    K->>M: R1 GetReplicaList（查副本位置）
    K->>A: R1 读副本数据
    A-->>K: 数据（RDMA）
    K->>M: R2 Remove(key)
    Note over M: key 不存在，不可读（重建窗口）
    K->>M: R3 PutStart(with_hard_pin，master 重新分配位置)
    Note over K: R3 数据 RDMA 写入新分配的 DRAM
    K->>M: R3 PutEnd
    Note over M: hard pin 固化 ✓
    K->>M: R4 GetReplicaList 校验
    Note over K,M: 取消：无 unpin（两版本或运算保留，§2）——再读删写一遍（不带 hard_pin 重 put）
    end
```

- S2 的发起方身份 = kvcm 自己的 UUID（F3①，方案一，当前路径）。借名（方案二）做不到，不是当前路径。候选 ② 当前不做
- 效果与代价（保护语义、断线窗口、持续开销）见 §2 对比表；取消方式的机制依据见「pin 的取消」节

**⑤ demote（DRAM→SSD；三种形态：绿 = 写穿、橙 = 写回、蓝 = kvcm 把副本搬进自己的段再落到自己的盘，§3 / §4）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant M as master
    participant E as 引擎 A（DRAM 副本所在）
    participant ES as 引擎 A 本机 SSD
    participant KS as kvcm 本机 SSD

    rect rgb(223, 242, 223)
    Note over K,KS: 写穿模式（部署时定）：put 完成时已自动落盘
    Note over M: kvcm 不用催——DRAM 副本何时被逐无所谓（只是缓存）
    K->>M: GET /batch_query_keys 核验盘副本在册（不用 GetReplicaList，那会续租）
    end

    rect rgb(255, 235, 214)
    Note over K,KS: 写回模式（部署时定）：只能促不能定，落盘时机在池
    K->>M: ① unregister_keepalive（保活中的 key 驱逐直接跳过，永不落盘）
    Note over M: ② 等满一个 lease TTL（不查剩余租约）→ key 进驱逐候选
    Note over M,E: ③ 等池内存紧张触发驱逐（时机不可控，池不满就永不落盘）
    M->>E: ④ 驱逐选中：派 offload 任务给副本所在引擎
    E->>ES: ⑤ 数据落盘
    Note over M: ⑥ 释放 DRAM 副本
    K->>M: ⑦ GET /batch_query_keys 核验 local_disk（DFS 不算；不用 GetReplicaList，那会续租）
    end

    rect rgb(222, 235, 247)
    Note over K,KS: 确定性路径：kvcm 把副本搬进自己的段和自己的盘（与 §4 retain「kvcm 自己挂段挂盘」同一套）<br/>必须先有自己的段——offload 只收本机内存副本
    K->>M: ① 挂 DRAM 段 + 本机盘（通道靠自封装 .so 补，见 §4）
    K->>M: ② copy / move 副本到 kvcm 自己的段
    K->>KS: ③ 盘侧心跳取 offload 任务，写进自己的盘
    K->>M: ④ NotifyOffloadSuccess 上报登记（无在途任务也登记，F1）
    end
```

- 「立即清 DRAM 副本、只留盘副本」走不通：`BatchReplicaClear` 限 key 的 client_id（F6②）——与「写回模式无确定性 demote」同属真功能缺口（§1 能力边界）

**⑥ promote（SSD→DRAM；三路径时序：绿 = 被动、橙 = kvcm 主动触发、蓝 = kvcm 读删写，§3）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant M as master
    participant R as 读请求引擎
    participant H as 盘副本所在引擎（登记 client）

    rect rgb(223, 242, 223)
    Note over K,H: 被动路径（真实读流量驱动）
    R->>M: GetReplicaList（处理读请求查副本位置；key 只剩盘副本；每次调用命中计数 +1）
    Note over M: 计数达阈值（默认 2）且 DRAM 不紧张<br/>（内存接近满时不批——提回也马上被逐）
    M->>H: 派提升任务
    Note over H: 读本机 SSD → 写 DRAM
    H->>M: NotifyPromotionSuccess（完成）
    end

    rect rgb(255, 235, 214)
    Note over K,H: kvcm 主动触发（轻，不等真实流量）
    K->>M: 反复调 GetReplicaList 至计数过线（与真实流量同池累计）
    Note over M: 同样要 DRAM 不紧张才派任务
    M->>H: 派提升任务
    Note over H: 读本机 SSD → 写 DRAM
    H->>M: NotifyPromotionSuccess（完成）
    end

    rect rgb(222, 235, 247)
    Note over K,H: kvcm 读删写（重，确定性自搬，不管 DRAM 紧不紧张）
    K->>M: ① GetReplicaList（查盘副本在哪台引擎）
    K->>H: ② 读盘副本数据
    H-->>K: 数据（H 读本机 SSD 后传出）
    K->>M: ③ Remove
    Note over M: key 短暂不存在（重建窗口）
    K->>M: ④ PutStart（master 分配 DRAM 位置）
    Note over K: ⑤ 数据 RDMA 写入目标 DRAM
    K->>M: ⑥ PutEnd
    K->>M: ⑦ GetReplicaList 校验
    end
```

- 绿色与橙色的差别**只在触发者**（真实读流量 vs kvcm 反复调），master 派任务后的搬运链路完全相同——kvcm 触发同样依赖盘副本所在引擎在线
- `ExistKey` 触发不了 promote（只授 lease、不计命中次数）；池的主动 RPC 链（`PromotionAllocStart`）只许盘副本所在引擎执行，kvcm 用不了——以上两条 kvcm 路径不依赖它；copy/move 接不了 SSD（F7 介质边界）

**⑦ retain（源引擎下线后 KV 还在；五方案时序：绿 = 正式路径、橙 = 过渡手段、灰 = 接受现状，§4）**

```mermaid
sequenceDiagram
    participant E as 引擎 A
    participant M as master
    participant K as kvcm
    participant B as 其他引擎
    participant KS as kvcm 本机 SSD
    participant DFS as 共享 3FS

    rect rgb(223, 242, 223)
    Note over E,DFS: 正式路径①（main）：DFS 副本——解整机灭失（前提：部署 3FS）
    E->>DFS: put / demote 写共享 3FS
    E--xM: 引擎全灭
    Note over M: 下线清理不删 DFS 副本<br/>但用量到高水位后，lease 过期且没 pin 的会被 LRU 逐，要续租
    B->>DFS: 挂同一 DFS 的机器可读
    end

    rect rgb(255, 235, 214)
    Note over E,DFS: 过渡①：move / copy 到还活着的段——E5 证实有效（清理按 seg 维度）
    K->>M: CreateMoveTask 或 CreateCopyTask（目标是另一台还活着的引擎的段）
    E--xM: 源引擎死
    Note over M: 副本所在 client 已换成目标段的 client（F6b）→ 存活
    end

    rect rgb(255, 235, 214)
    Note over E,DFS: 过渡②：kvcm 自己挂段挂盘——不依赖任何引擎存活的兜底（远期确定可行）
    K->>M: 挂 DRAM 段 + MountLocalDiskSegment
    K->>M: copy / move 副本到 kvcm 自己的段
    K->>KS: 盘侧心跳取 offload 任务，写进自己的盘
    K->>M: NotifyOffloadSuccess → AddReplicaForRetainedClient 登记盘副本
    E--xM: 引擎全灭
    Note over M: kvcm 名下盘副本存活；代价 = kvcm 带盘、变有状态，承担带宽与可用性
    end

    rect rgb(255, 235, 214)
    Note over E,DFS: 过渡③：用旧 client_id 接管盘上数据——引擎已死透时唯一能把盘上东西接回来的路
    E--xM: 源进程死（数据已在盘上）
    K->>M: MasterClient(旧id) + MountSegment（参数自己填）
    K->>M: NotifyOffloadSuccess（endpoint 更新成新进程的）
    Note over M: 盘副本回到这个 client_id 名下；内存里那份已经没了
    end

    rect rgb(230, 230, 230)
    Note over E,DFS: 或接受现状：副本全在死引擎 seg 上的 key 整 key 消失，预热投入重来
    end
```

- 降到源引擎自己的盘、但没人接管：盘副本登记在引擎的 client 上，引擎一死登记就清（§3）。改 key 的 `client_id` 也留不住：改的是鉴权字段，副本还在原段上（F6b）
- 内存里那份随进程消失，所以要在引擎消失前把它转成别的载体：搬到还活着的段（过渡①）、搬进 kvcm 的段再落盘（过渡②）、或本来就直接写进 DFS（正式路径①）

**⑧ remove（release 四级时序：绿 = 软释放、蓝 = 主动 Remove、灰 = 全池清；决策归 D1 §6，§4）**

```mermaid
sequenceDiagram
    participant K as kvcm
    participant T as kvcm 台账（sqlite）
    participant M as master
    participant E as 各引擎 client
    participant R as Router/索引

    rect rgb(223, 242, 223)
    Note over K,R: 级一：软释放（默认级）
    K->>K: unregister_keepalive（保活注册表摘除，图③）
    Note over M: lease 到期失效（测试床 11s）→ 池驱逐兜底回收
    end

    rect rgb(223, 242, 223)
    Note over K,R: 级二：demote 降层（留 SSD 不删）——完整时序走图⑤
    K->>M: 停保活 → 等满一个 lease TTL → GET /batch_query_keys 核验盘副本
    end

    rect rgb(222, 235, 247)
    Note over K,R: 级三：主动 Remove（仅「确认没人用」）
    K->>T: 按台账校验目标 key 的模型归属（防跨模型误删）
    K->>M: Remove / BatchRemove（按 key 精确删）<br/>或 RemoveByRegex（配命名空间前缀，如 qwen3:v2:.* 删整个模型版本）
    Note over M: 两道保险：lease 未过期拒删、任务在途拒删<br/>被拒 → 等 lease 过期再删；force=true 跳过保险强删（慎用）
    K->>T: 清台账
    K-->>R: 索引条目同步清（池无删除事件通道，D1 F10/F14）
    end

    rect rgb(230, 230, 230)
    Note over K,R: 级四：RemoveAll 全池清（运维重置）
    Note over M: 0.3.11：同步调用，阻塞到清完
    M->>E: main 异步：master 置标志
    E->>E: 轮询 PollRemoveAll → 各自清盘（F13③）
    K->>M: 台账比对确认完成
    end
```

- `BatchReplicaClear`（定点清副本）**不进图**：限 key 的 client_id 自调（F6②），kvcm 调不动——仅引擎下线前自清理场景归引擎用

**⑨ 复合流程——Router 的介入点（全在流程层，不在原子操作层；三段时序）**

```mermaid
sequenceDiagram
    participant R as Router
    participant K as kvcm
    participant M as master
    participant E as 引擎 A
    participant C as 控制面

    rect rgb(223, 242, 223)
    Note over R,C: P1 prefetch 预热（Router 结果介入）
    K->>M: ① copy + 核验（图①）
    K-->>R: ② READY（副本写好，可调度）
    R->>E: ③ 按新副本位置调度请求
    Note over K: ④ 保活注册（注册表）→ 周期续租（图③）
    end

    rect rgb(255, 235, 214)
    Note over R,C: P2 会话结束降层（Router 输入介入，D1 §6）
    R-->>K: ① 会话结束线索
    K->>M: ② 停保活 + demote（图⑤）
    end

    rect rgb(222, 235, 247)
    Note over R,C: P3 计划下线（Router 流程介入，§4）
    R->>E: ① 摘流（不接新请求，在途跑完）
    K->>M: ② 迁 KV（copy/move/demote；或 CreateDrainJob 批量，job 级可取消，图②）
    E->>M: ③ GracefulUnmountSegment（宽限期 = 迁移的时间窗保障）
    C->>E: ④ 缩容停引擎
    end
```

- 总结：原子操作由 kvcm 与 master/池完成；Router 只在复合流程的输入（会话线索）、结果（READY）、编排（下线）三处出现——「kvcm 管 KV、Router 管请求」的职责分界

## §2 pin

### 要解决的问题

- kvcm 预热的副本在池中无任何驱逐保护（D1 F5），池满被 LRU 逐掉则预热白做
- pin 操作 = kvcm 把指定 key 保护起来，不被驱逐

### 被否决的候选

- **不做，靠驱逐兜底**
  - kvcm 只 pin 自己预热的少数 key，pin 与未 pin 的差异正是优先级语义——不能没有
- **引擎写入时源头带 pin**
  - 侵入改引擎；且引擎不知道哪些该 pin，全 pin 则第一轮驱逐无候选、直接进第二轮——pin 失去区分度 = 没有 pin
- **读锁（kvcm 持续持有读引用挡驱逐）——机制不存在**
  - 设想：refcnt>0 的副本被驱逐硬过滤跳过（F8），kvcm 挂住一个读引用即可 pin
  - 实情：读者的保护是 lease 不是 refcnt——`GetReplicaList` 两版本只授 lease（`master_service.cpp:1113` @0.3.11），不碰 refcnt；refcnt 的增减全在 copy/move/offload/promotion 任务路径（`:1936`/`:2151`/`:2890` @0.3.11），是**任务级**保护、master 内部自用——两版本均无「读者持引用」RPC，kvcm 无锁可持
  - 想要此形态只能池侧扩展（给 mooncake 加读者引用 RPC），不作现役方案

### soft pin 级（驱逐排最后，极端情况可逐）：有条件可用的空写 upsert

> 有条件可用（v0.3.13.post1）。通道 YES（0.3.11/0.3.12 为 NO）。
> **地址复用误判** 用 **replica id** 关闭：`GetReplicaList` 旧 id vs `UpsertStart` 返回 id；**仅 id 不同**才 Revoke；id 同只 End（End 失败不 Revoke）。地址不作 Start 后 Revoke 依据；Start 形状不明也不 Revoke。
> `pin`：admin 查盘/size/address；native `GetReplicaList` 授 lease + 取 id。
> **同前缀串行化（未做）**：`GetReplicaList` 续租仍可打穿 demote TTL；修法是前缀级互斥。ABI / 真机见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)「soft pin 真机记录」。

#### 限制、原因与 case

先看三种 Case：

| Case | 触发 | `UpsertStart` 行为 | 空写处理 | 精度影响 |
|---|---|---|---|---|
| **B** | key 存在，size 一致 | 复用旧 buffer（**同 ReplicaID**），COMPLETE→PROCESSING | **id 相同** → `UpsertEnd`，pin 生效 | 无：旧数据留在原 buffer |
| **C** | key 存在，size 不同 | 旧副本进 `discarded_replicas_` 延迟释放（默认 600s）；分配新 buffer（**新 id**） | **id 不同** → `UpsertRevoke`，不 End | 不 End；最坏 key missing → 重算 |
| **A** | `UpsertStart` 判定时 key 不存在（list 后被删 / 逐，惰性清理清空副本，或抢占 processing 后无 COMPLETE） | 分配新 buffer（**新 ReplicaID**） | **id 不同** → `UpsertRevoke` | key missing → 重算；地址复用误判关闭 |

**1. 前置条件：不满足就不钉（或 Start 后靠 replica id 撤回）**

1. **key 存在，且仍是同尺寸（Case B）**
   - 原因：`UpsertStart` 按「key 是否存在、size 是否一致」分 A/B/C；只有 Case B 复用旧 buffer（同 id），空写不填数据也不会改变已有 KV。
   - 不满足：
     - key 不存在 → Case A：分配新 buffer（新 id）；与 list 旧 id 比对失败 → `UpsertRevoke`，key missing → 重算。
       - 注意：native 先 `GetReplicaList`；开始时就不存在则 list 失败，不进 `UpsertStart`。Case A 发生在 list 之后、`UpsertStart` 判定前 key 被删 / 逐，或 Start 开头惰性清理 / 抢占 processing 后无 COMPLETE。
     - size 不一致 → Case C：新 buffer、新 id → id 不匹配 → `UpsertRevoke`。
   - 覆盖范围：A/C 靠 **id** 识别；地址复用误判已关闭（见下「4. 数据安全」）。
2. **单 slice（`put_step=1`）**
   - 原因：native 空写一次只传一个 `size`，`UpsertStart(key, {size}, config)` 只表达一个 slice；多 slice 的 key 用单 slice 空写会尺寸错配或只覆盖部分 buffer。
   - 不满足：`pin` 直接抛 `UnsupportedCapabilityError`，不发 RPC。
3. **无盘副本（`disk_replicas == 0` 且 `local_disk_endpoints` 为空）**
   - 原因：Case B 把所有 COMPLETE 副本（含 LOCAL_DISK / DISK）标成 PROCESSING；`UpsertEnd(ALL)` 的 `is_target_replica` 只恢复 memory / nof / dfs，不恢复 LOCAL_DISK / DISK。空写收尾盖不住盘副本，会把 key 留在不一致状态。
   - 不满足：`pin` 在 admin 阶段拒绝，不发 Upsert。
4. **单内存副本，且 admin 能读到 `size` / `buffer_address`**
   - 原因：Start 前用地址/size 与 `GetReplicaList` 结果做 sanity；主判据是 id。多内存副本无法用一个地址代表，且 id 比对也要求 sole memory。
   - 不满足：`pin` 抛 `StoreClientError` / `QueryError`，不发 Upsert。
   - **NoF 处理**：admin 把 `values` 收进 `memory`，`nof_values` 单独收进 `nof`。`pin` 只要求 `memory` 单副本，因此：
     - memory + NoF：可以空写；`UpsertEnd(ALL)` 会一起收 NoF。
     - NoF-only：`memory` 为空，`pin` 拒绝（native 只认 `MemDesc` 取 id）。
     - 核验 READY 也只认 `memory`，NoF 不再被当成 DRAM。
5. **key 不被并发重写**
   - 原因：admin query、`GetReplicaList` 与 `UpsertStart` 不是同一事务；另一个写者可以在中间改写 key。
   - 额外 case：另一个写在途时，`UpsertStart` 会立即抢占 processing；若抢占后无 COMPLETE，落 Case A（新 id → Revoke）。
   - **id 比对**挡住 A/C（含地址复用）；**挡不住同尺寸并发重写**（对方也走 Case B 时 id 仍可能匹配——未确认假设）。

**2. lease 能挡什么、挡不了什么**

1. **能挡驱逐**
   - 原因：`BatchEvict` 的硬过滤是 `lease 未过期 → 跳过`（F8）。
   - case：native `GetReplicaList` 授 lease，或持续 keepalive / 读，租约在 TTL 内。
2. **能挡非 force 的 `Remove`**
   - 原因：`Remove` 里 `!force && !IsLeaseExpired()` → `OBJECT_HAS_LEASE`。
   - case：调用方 `remove(force=False)`，lease 未过期。
3. **挡不了 `Remove(force=true)`**
   - 原因：force 明确跳过 lease 检查；这是 API 语义，不是 bug。
   - case：调用方强删 key。
   - 后果：key 消失；下一次 pin 在 `GetReplicaList` 失败（不会空写）；强删落在 list 与 `UpsertStart` 之间 → Case A、新 id → Revoke（可重算）。
4. **挡不了 client 死亡后的 stale 清理**
   - 原因：清理按副本所在 client / seg 维度走，不看 key 的 lease（F6b）；副本全在死 client 上时整 key 消失。
   - case：引擎进程死亡、client TTL 过期、stale handle 清理。
   - 后果：清理落在 list 之后、`UpsertStart` 判定前，或由 Start 开头惰性清理触发 → Case A；开始时已不存在则 list 失败。
5. **挡不了 `UpsertStart` 的 Case C**
   - 原因：目标版本 `UpsertStart` 只看 size，没有 `has_read_lease` 门槛；lease 不阻止丢旧副本、分新 buffer。
   - case：同一 key 被不同 size 的写 / 空写覆盖。
   - 后果：新 buffer、新 id → id 不匹配 → `UpsertRevoke`；key missing → 重算。Case C 旧 buffer 延迟释放（默认 600s），与 id 判据无关。
   - 版本差异：main / v0.3.14 才有 `has_read_lease` gate；目标版本没有。
6. **挡不了 lease 过期后的驱逐**
   - 原因：lease 是限时保护；续租中断 / 超时后，`BatchEvict` 不再因 lease 跳过。
   - case：`pin(SOFT)` 只靠 native `GetReplicaList` 授 lease（不 `register_keepalive`）；或 list→Start 超过 lease TTL；或保活被注销。
   - 后果：key 可能被逐；驱逐落在 list 之后、`UpsertStart` 之前才走 Case A，否则 list 失败。
7. **“加一个读”不是加引用**
   - 原因：读只授 lease，不碰 refcnt；mooncake 没有读者持引用的 RPC。refcnt 是 copy / move / offload / promotion 的任务级保护。
   - 结论：读与 keepalive 同性质，挡不了 force Remove / Case C。

**3. soft pin 自身的语义边界**

1. **只排第二轮驱逐，不是绝对不可逐**
   - 原因：`BatchEvict` 先逐无 soft pin 的；第一轮不够且 `allow_evict_soft_pinned_objects`（默认 true）时，第二轮仍逐 soft pin 的（F8）。
   - case：池压力大、第一轮候选不足。
   - 结论：soft pin = “最后才逐”，不是 hard pin；要长期防驱逐只能用创建时 hard pin（本接口不提供）或 keepalive（register_keepalive + 持续 renew_once；force Remove 仍能删）。
2. **TTL 到期，续 lease 不续 soft pin**
   - 原因：目标版本 `GrantReadLease` 明确 “Soft-pin lifetime is intentionally independent from reads”；读 / `exists` 只续 lease。
   - case：只 register_keepalive + renew_once，不重新空写。
   - 后果：默认 30min 后 soft pin 失效；要继续 pin 必须周期性重新空写（`SoftPinAction::ENABLE`）。
   - 补充：`pin(SOFT)` 做 admin query + native `GetReplicaList`，不 `register_keepalive`；要 lease + soft pin 双保护，需额外调 `register_keepalive`。
3. **空写窗口内 key 不可读**
   - 原因：`UpsertStart` 把 COMPLETE 副本标成 PROCESSING，`UpsertEnd` 才恢复；窗口内读者看不到 key（F3④）。
   - case：每次空写 / 续期。
   - 后果：毫秒级不可读；不丢数据，但读请求可能重试。
4. **Start 与 End 之间崩溃 / End 失败（方案 1）**
   - 原因：没有扫任务记录补 `End` / `Revoke` 的恢复机制；方案 1 在已确认 Case B 时 **禁止** 对 End 失败调 Revoke（防 Erase，F5）。
   - case：kvcm 进程在 `UpsertStart` 后、`UpsertEnd` 前死亡；或 `UpsertEnd` RPC 失败。
   - 后果：native / `pin` **抛异常**（本次操作失败，进程不因此退出）；副本留在 PROCESSING，key 不可读；需要后续恢复（本次不做；见后续路径 2）。
5. **失败不是进程终止**
   - `empty_soft_pin` 的 `fail()` 只 `throw std::runtime_error`（含「已钉上」部分成功列表）；上层 `try/except` 接住即可。
6. **`client_id` 被改写成 kvcm 的 UUID**
   - 原因：upsert 无条件执行 `metadata.client_id = client_id`（F3①）；`MasterClient::UpsertStart` 只能发自己的 UUID，不能借名。
   - 后果：key 的写中止 / 副本清理权限归 kvcm；目前没感受到权限影响；kvcm 重启同 UUID 重注册未实现。
7. **部分 key 失败不回滚**
   - 原因：逐 key 循环；失败时前面的 key 已经钉上，没有跨 key 事务。
   - 后果：错误消息列出已成功的 key；调用方需要知道“部分成功”，且不会回滚。
8. **admin 查询失败**
   - 短回或 `ok=false` 时，`pin`、`_verify_missing`、`demote` 都抛 `QueryError`（可重试），不会进入空写或误判缺副本。
   - 只有全部 key 都返回且 `ok=true` 后，才按副本内容判 READY / 缺盘 / 缺副本。

**4. 数据安全残余与工程边界**

1. **空写本身不写数据**
   - Case B：旧 buffer 原地复用（**同 ReplicaID**），数据还在；`UpsertEnd` 标回 COMPLETE，安全。
   - Case A/C：新 buffer / 新 id；id 不匹配 → 不 End，走 Revoke → 最坏 key missing → **可重算**。
2. **地址复用误判（空写误 End）——已用 replica id 关闭**
   - 判据：`GetReplicaList` 旧 memory id vs `UpsertStart` 返回 id；同 id → Case B → End；异 id → Case A/C → Revoke，不 End。
   - 地址/size 只在 Start 前与 list/调用方比对；Start 后不作 Revoke 依据；形状不明 → 失败**不** Revoke。
   - 真机：删 key → id 必变，见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)「soft pin 真机记录」。残余：End 失败/形状不明留 PROCESSING；每 key 一次 GetReplicaList（可升 Batch）；only_in_place / RMW 未做。
3. **ABI 残余**
   - `mooncake_pin_api.h` 手写镜像；`EndResult` / `GetReplicaListResponse` 按 `tl::expected`。编译通过≠布局一定对。
4. **版本依赖（空写扩展不是跨版本通用）**

| 版本 | soft pin 配置 | `UpsertEnd` 签名 | `has_read_lease` gate | 本扩展可用性 |
|---|---|---|---|---|
| v0.3.11 / v0.3.11.post1 | `with_soft_pin` bool | `string` | 无 | ❌ 与 `SoftPinAction` / `ObjectMeta` 不兼容；要另写 bool 扩展 |
| v0.3.12 / v0.3.12.post1 | `with_soft_pin` bool | `string` | 无 | ❌ 同上；Case B 机制本身可用，但当前 native 扩展不兼容 |
| v0.3.13-rc1 / rc2 / v0.3.13 / **v0.3.13.post1** | `SoftPinAction` | `ObjectMeta` | 无 | ✅ 目标基线是 post1；rc / 0.3.13 机制相同，但未单独验证 |
| v0.3.14-rc1 | `SoftPinAction` | `ObjectMeta` | 无 | ⚠️ 机制可用，但非目标基线，未验证 |
| v0.3.14-pre / pre-2/3/4 / v0.3.14 / main | `SoftPinAction` | `ObjectMeta` | **有** | ❌ 有租约且全内存时走 Case C；有非内存副本直接 `OBJECT_HAS_LEASE` |

- 目标版本 = **v0.3.13.post1**（master / client 同版本）；当前 native 扩展只对这个版本承诺。
- 其他版本相关依赖（都按目标版本核对）：
  - `UpsertStart` / `UpsertEnd` / `UpsertRevoke` 在 `libmooncake_store.so`（扩展须同时链它；真机已验，见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)）。
  - `GET /batch_query_keys` 的 `values` 返回 `AllocatedBuffer::Descriptor`，含 `size_` / `buffer_address_`。
  - `ReplicateConfig` / `SoftPinAction` / `CallResult` / `Replica::Descriptor` 的布局；手写头文件只镜像目标版本。
  - Case C 旧 buffer 延迟释放（`put_start_release_timeout`，默认 600s）；与 **id** 判据配合（新 id ≠ 旧 id）。
  - `GrantReadLease` 不续 soft pin（目标版本）；0.3.11 的 `GrantLease` 会同续 soft pin（F9），续期策略不同。
- 注意：`SoftPinAction` 不是唯一门槛。0.3.11 / 0.3.12 即使只有 bool，`UpsertEnd` 也还是 `string` 签名；0.3.14-pre 起即使 API 名字相同，gate 也会让有租约的同尺寸空写走 Case C。
- **升级注意（自己授的 lease）**：当前 `pin` 靠 native `GetReplicaList` 授 lease。目标 v0.3.13.post1 无 `has_read_lease` gate，该租约不会把同尺寸空写推成 Case C。换到 main / 0.3.14-pre+ 后，**list 自己授的 lease 就足以触发 Case C**；升级前必须改 pin 路径或关闭空写。

5. **调用方**
   - 本 soft pin PR 只交 L3 `pin(SOFT)`；**不接 L2**（prefetch READY 后谁调 pin 另开 PR）。
   - 真机靠单独冒烟，见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)；不靠主流程流量。

#### 实现要点

- 流程：admin 取 `size_`/`buffer_address_`、拒盘副本 → native `GetReplicaList`（旧 id + 授 lease；地址/size sanity）→ `UpsertStart` → **比 id**：同 → `UpsertEnd`；异 → `UpsertRevoke`；Start 形状不明 → 失败不 Revoke。目标版本无 lease gate。
- mooncake 不改。`_empty_pin.so` 链 `store.so` + `libmooncake_store.so`（F12）。
- client_id：空写改成 kvcm UUID（方案一，F3①）。
- soft pin TTL 默认 30min 自持；lease 先过期后只在第二轮驱逐里排后。续 soft pin 要再空写。
- Start–End 窗口 key 不可读（毫秒级）。每 key 一次 `GetReplicaList`（可升 `BatchGetReplicaList`，未做）。

#### 空写失败收尾：方案 1 + replica id（当前）与后续优化路径

| 分流 | 行为 | 调用方 |
|---|---|---|
| id 相同（Case B） | 只 `UpsertEnd` | 成功则钉上 |
| id 相同后 End 失败 | 不 Revoke；抛异常 | 本次 pin 失败；可能留 PROCESSING |
| id 不同（Case A/C） | `UpsertRevoke`；抛异常 | key missing → 可重算 |
| Start 形状不明 | **不** Revoke；抛异常 | 可能留 PROCESSING；勿误 Erase |

备选未做：② id 不同也不 Revoke；③ 池侧 only_in_place；④ 只用 keepalive；⑤ `BatchGetReplicaList`。

#### 真机验证

soft pin 真机的环境、ABI/链接问题、用例结果与未覆盖项见
[demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)「soft pin 真机记录」。

- **手写 ABI 镜像**：`mooncake_pin_api.h` + 本机编 `_empty_pin.so`；wheel 无 `.h`，无运行时 ABI 证明。升 wheel **必须**重跑 `build_empty_pin.sh` 并做行为验；版本号对不上不等于布局对，同版本号不同构建也挡不住。

#### soft pin 的其他方案

| 方案 | 安全性 | 代价 | 状态 |
|---|---|---|---|
| 空写 upsert（方案 1 + replica id） | Case B：id 同→End；A/C：id 异→Revoke（可重算）；**地址复用误判关闭** | native + `GetReplicaList` | 有条件可用 |
| 真实写入带 pin | Case C 新 buffer 有数据 | 数据过 kvcm | 未实现 |
| 池侧 only_in_place / pin-only | 非原位直接失败 | fork mooncake | 未实现（=备选 ③） |
| 引擎源头带 pin | 安全但引擎不知何时 pin | 改引擎 | 否决 |
| 读锁 / refcnt | 无读者引用 RPC | — | 否决 |
| keepalive | 只护 lease | 持续续租 | 已有（≠ soft pin） |

- 满足 Case B 前置时可宣称有条件可用；地址复用误判由 replica id 关闭（非 only_in_place）。

### hard pin 级（绝对不可驱逐）：不接受 `pin(HARD)`

- mooncake 的 hard pin 是创建时属性：`hard_pinned` 在 `ObjectMetadata` 里是 `const`，只有首次 Put/Upsert 带 `with_hard_pin` 才能设；已有 key 只能改 soft pin（F1）。所以 `pin(HARD)` 没有合法的 post-hoc 实现。
- 因此 `pin(HARD)` 直接拒绝（`UnsupportedCapabilityError`）；登记保活只提供 lease 保护，不是 hard pin。`hard_pin_after` 保持 NO。
- 要 lease 保护的调用方显式调 `register_keepalive()`：保护强度 = lease 窗口（默认见 F9），不是 hard pin；`unregister_keepalive` / 失联 / 到期后失效，`Remove(force=True)` 仍能删。
- 候选 ② 读删写（读出数据 → `Remove` → 带 `hard_pin` 重 put）能拿到真 hard pin，但代价太大（数据过 kvcm、需要读路径 / buffer、`client_id` 改写、重建窗口不可读），**不做**。
- 结论：当前实现不提供 post-hoc hard pin；真 hard pin 只能在创建时带，或后续改池 / 引擎，不在当前实现范围。

### pin 的取消

- **hard 级 lease 保护的取消（显式 `unregister_keepalive()`，当前路径）**：停止续租，等满一个 lease TTL 后自然失效（= §4 软释放级）。无「立即撤销 lease」RPC（背景概念节，两版本同），也不查剩余租约。窗口 = master 的 `default_kv_lease_ttl`，kvcm 不改这个值
- **空写 soft pin**：主动取消 = 空写传 `SoftPinAction::DISABLE`（目标版本三态）；或停止续期等 TTL 到期自动失效。空写扩展对着目标版本；v0.3.11/v0.3.12 的 `soft_pin_after` 通道是 NO，不走这条空写；v0.3.11/v0.3.12 的布尔坑（忘带 true 会清 pin，F1）因此不是当前取消路径
- **读删写（候选 ②，不是当前路径）**：**没有 unpin**——两版本都是或运算保留（`with_hard_pin || IsHardPinned()`，`master_service.cpp:1741-1742` @0.3.11 / `:6068` @main；`hard_pinned is const`，`:1696` @0.3.11）——取消 = 再读删写一遍（读出 → Remove → 不带 hard_pin 重 put）。当前不做
- 操作集因此不单列 unpin：取消分别由 `unregister_keepalive`（hard 级 lease 保护）/ 空写 `SoftPinAction::DISABLE`（soft pin）/ remove 系 覆盖

### client_id 问题：方案一是当前路径（空写与读删写重建都会面对；读删写当前不做）

- 起因：upsert/put 必然把 client_id 改成调用方（F3①）。client_id 方案面对的问题只剩「写中止权限的 client_id」（Revoke/在途写撤销）——key 的 client_id 下线不清远端副本（F6），不存在需要防的级联删除

| | 方案一：client_id 改归 kvcm（当前路径） | 方案二：不改 client_id（借名，不是当前路径） |
|---|---|---|
| 做法 | kvcm 传自己的 UUID（自己就是 client，天然持有；sqlite 持久化，重启同 id 重注册） | kvcm 先查得原 client_id UUID，调用时原样传回（F4） |
| mooncake 代码 | **不改**。`_empty_pin.so` 链 `store.so`+`libmooncake_store.so`（F12）。空写把 client_id 写成 kvcm | **要改**：暴露 key→client_id，且 UpsertStart 能带别人 UUID。当前做不到 |
| client_id 语义 | 改变：kvcm 成在途写与 `BatchReplicaClear` 的权限持有者，kvcm 死期间这些权限锁死；缓解两道：① UUID 持久化 + 重启快于 master 心跳超时，kvcm 复活即恢复；② kvcm 死透（UUID 也丢）时，任一 client 对 key 调 upsert 即可把 client_id 改写成自己、接管权限——upsert 不验身份（F4），这是死透时的逃生门。key 的 client_id 下线行为两方案无差异——本就不清远端副本（F6b） | **不变**（维持现状语义） |
| 引擎配合 | 无 | 无（补丁打在 master，引擎零感知） |

- **当前决定**
  - 方案一。`_empty_pin.so` + 本地头（F12）。UUID 持久化 / 重启同 id 重注册尚未做。
  - 借名做不到。
  - 收尾：id 同后 End 失败不 Revoke；id 不同才 Revoke；崩溃 / 形状不明留 PROCESSING，无恢复（F5）。
- **方案二仍缺的外部条件（不是当前路径）**
  1. mooncake 代码可改性——多人合作的开源项目，不是单方说了算
     - 上游提 PR（纯暴露只读接口，接受度预期高，节奏不可控）或 fork 维护本地 patch——是**独立成本**；升级拿 publisher 是官方功能零 patch，与此无关
  2. 借名还要 master 暴露「key → client_id」，并且客户端调用能带上别人的 UUID。当前 `MasterClient::UpsertStart` 两样都没有
- client_id 方案与 retain 已脱钩（E5 闭环：改 client_id 救不了副本，§4 不定它）——本决策只看空写把权限写成 kvcm 的
- 硬钉不通过 pin：`pin(HARD)` 拒绝，要 lease 保护显式 `register_keepalive()`，不碰写路径。client_id 改写只发生在 soft pin 空写上

## §3 demote / promote（层间迁移）

### 语义

- **demote**（原子操作）：把 key 从 DRAM 层降到 SSD 层，**不删**——数据还在池里，读路径照常可用（client 读优先级：内存副本 → 本地盘副本 → 远端盘副本，`real_client.cpp:2523-2553` @0.3.11）
- **promote**（原子操作）：demote 的逆操作，把 key 从 SSD 层提回 DRAM 层
- **触发由策略层决策**，典型场景
  - 会话结束：KV 留 SSD 等会话回来
  - KV 变冷：长期未命中，省 DRAM——冷热判定依据 kvcm 自己的台账与命中观测（sqlite）；池内部的命中统计（CountMinSketch）只服务池自己的 promote 准入、不对外查询
  - **DRAM 压力冷热分级**：DRAM 快满时把冷的挤到 SSD，热的留 DRAM——存储分层的标准用法
  - 实例计划下线：下线前把 KV 降层保存
- demote/promote 与 keepalive 是**独立操作**，但写回模式下有一处机制依赖：落盘由驱逐触发，而保活中的 key（lease 未过期）被驱逐硬过滤跳过（F8）——所以写回模式下 demote 想生效，须先停保活并等 lease 过期，否则驱逐永远轮不到它。写穿模式（put 时已落盘）和 promote（读盘写 DRAM，不经驱逐）都不受保活影响。「停保活」不等于「降层」，它是策略层的动作，不是 demote 语义的一部分
- **存储形态：mooncake 统一管理**——引擎实例挂本机 SSD（`MountLocalDiskSegment`），DRAM + SSD 构成多级 tier；**kvcm 主路径不持存储**，只发控制指令。远期 kvcm 也可挂本机 SSD 把空闲资源用满——挂后 kvcm 名下盘副本可作 retain 的兜底（§4）
- **copy/move 对两个方向都用不上**（F7 介质边界，两版本一致）：disk 不在 seg 名字空间——demote 拿 disk 当不了 copy/move 的**目标**；SSD 副本没有 seg 名——promote 拿它当不了 copy/move 的**源**。跨介质三条路：池通道（offload / promotion）、kvcm 读写组合（读删写）、kvcm 自己挂 SSD 登记（§4「kvcm 自己挂段挂盘」）
- **版本说明**：本节的机制结论（介质边界、offload/promotion 通道、无立即降层入口）0.3.11 与 main 一致（main 增量全清单见 F13，均不改变本节主路径）

### 存储领域的冷热分级对照

- mooncake 的两种 offload 模式正好对应存储分层的两种经典写策略
  - **写穿（write-through）**：写入时同时落 DRAM 和 SSD——mooncake eager offload（`enable_offload=true, offload_on_evict=false`，put 完成即异步落盘）
  - **写回（write-back）**：先只写 DRAM，驱逐时才落 SSD——mooncake `offload_on_evict=true`
  - 对照：HiCache 的 `write_through` / `write_back` 策略（`hiradix_cache.py`，write_back 走 `_evict_write_back` 驱逐时回写）——同名同义
- FlexKV 是 inclusive 分层（put 先写 CPU 层、再补 SSD 层未命中块）；demote/promote 是存储分层的标准术语对（tiering：冷数据下沉、热数据上浮）
- 各产品降层对照（详见 [../docs/research/hbm-tier-and-offload.md](../../docs/research/hbm-tier-and-offload.md)）

| 产品 | 触发 | 搬运者 | 引擎死后副本 |
|---|---|---|---|
| FlexKV | 请求结束（`request_finished`→D2H） | 卸载组件自己 | 本机失效；REMOTE（Mooncake store 等）保留 |
| LMCache | forward 内逐层 `save_kv_layer` | MP server 自己（`gpu_connector/`） | 引擎崩时 MP server 的 L1 与持久 L2 均保留（无 fate-sharing）；MP server 重启后仅持久 L2 保留（无 retain 命令） |
| UCM | 策略调 `dump` | connector 自己 | store 保留 |
| Dynamo KVBM | `request_finished` settlement | OffloadEngine | G4 保留，G2/G3 随实例 |
| MemCache（昇腾） | put 时定介质 | LocalService | 池对象 Meta 保留 |

### demote 实现

- **前提（部署时定）**：池开 `enable_offload`，引擎实例挂本机 SSD；两种模式二选一（见上「写穿/写回」）
- **没有「立即降层」的单接口**：master 没有一个 RPC 能对它说「把 key X 现在搬去 SSD」——落盘只在两个时刻发生：写入时（写穿）/ 被驱逐时（写回）。所以 kvcm 的 demote 不是一个 RPC，而是一组动作的组合
- **kvcm 动作**（`demote` 按这个顺序做）
  1. 先确认前缀能展开成 key，并且 admin 已配置。否则直接失败，不注销保活
  2. `unregister_keepalive`
  3. `asyncio.sleep` 满一个 lease TTL。没有马上撤销 lease 的调用，也不查剩余租约。时长是构造参数 `lease_ttl_s`（daemon `--lease-ttl-s`，默认 10），必须与 master 的 `default_kv_lease_ttl` 一致。kvcm 不改 master 的这个值
  4. 用已有的 `GET /batch_query_keys` 看 `local_disk_values` 条数；DFS（`disk_values`）不算成功，因为 promotion 只从 LOCAL_DISK 提回。不用 `GetReplicaList` / `batch_get_replica_desc`，那会续租，把刚注销的保活又续上。每个 key 都有 LOCAL_DISK 副本才算成功，否则失败。失败或取消只恢复原本就有的保活行，并写回原来的 `registered_at`，不把窗口拨到现在。原来没有保活行不会新建。成功不加回
  - 落盘时机（kvcm 只能促、不能定）
    - 写穿模式：SSD 副本**写入时已有**——数据早已在盘上，DRAM 副本待自然驱逐释放即可（何时释放无所谓，它只是个缓存副本）
    - 写回模式：key 进驱逐候选后，池驱逐时自动先落 SSD 再释放 DRAM（`BatchEvict` 里 `PushOffloadingQueue`，`master_service.cpp:4545` @0.3.11 / `:11624` @main）——时机不可控：池不满就不驱逐、不落盘。这时 demote 失败。不读数据落盘，不调 `MountLocalDiskSegment`
- **缺口（真功能缺口，归池侧扩展）**
  - **写回模式下无确定性 demote**：offload 任务的入队时机只有 put 完成时（写穿）和驱逐选中时（写回）两处（两版本同）——kvcm 想让指定 key 立刻、确定性地落盘，做不到；池不满就永不落盘
  - 「立即清掉内存副本、只留盘副本」同属此缺口：`BatchReplicaClear` 校验请求者必须是 key 的 client_id（F6②），kvcm 的 UUID 对不上，调不动
- **确定性方案：kvcm 把副本搬进自己的段，再落到自己的盘**（与 §4 retain「kvcm 自己挂段挂盘」同一套）
  - 流程：kvcm 挂 DRAM 段与本机盘 → copy/move 副本到自己的段 → 盘侧心跳取到 offload 任务写进自己的盘 → `NotifyOffloadSuccess` 上报登记
  - 必须先有自己的段：`FileStorage::OffloadObjects` 只收本机内存副本（`IsReplicaOnLocalMemory`），offload 任务也只入队给源内存所在的 client
  - 通道：绑定在 `setup()` 时就能把段和盘挂好（`global_segment_size` 挂 DRAM 段、`enable_ssd_offload` + `ssd_offload_path` 挂盘），**挂段挂盘本身不用补通道**。缺的只是 kvcm 要在自己的进程里跑一个带这两个参数的 `setup()`——这是 kvcm 启动时的事，不是运行时能力
  - 代价：kvcm 从纯控制面变成数据面一环，要承担带宽与可用性责任——kvcm 不在了，这份副本也就没了。所以作为确定性备选，不作主路径

### promote 实现

- **被动路径（流量驱动）**：池开 `promotion_on_hit=true`——master 统计读命中频率（CountMinSketch），只剩盘副本的 key 命中达阈值（`promotion_admission_threshold`，默认 2 次）时，自动把提升任务派给盘副本登记 client：该 client 读盘 → 写 DRAM → 上报完成。会话回来、引擎开始读，热的盘副本被自动提回
- **kvcm 主动路径一：触发池的自动提回（轻，不等真实流量）**——L3 `promote(prefix)` 只打 `promote_hits` 次 `GetReplicaList`（默认 2），不带 target、不验证、不等待。落点由池派给盘副本登记 client。`check_promote(prefix, target=None)`：无 target 看每 key ≥1 memory；有 target 看 `build_plan` 是否落在该实例。查询走 `GetReplicaList`，授 lease、累计命中（可能再触发 promotion），不是只读。
  - **PromoteFlow（L2）**（READY = `PromoteResult.ready`，不是 `TaskStatus`）：
    - `run(prefix)`：已有任意 memory 或 L3 promote 后轮询到齐；反查 `memory_instance`——有持有方 → `ready=True`，对不上 → `ready=False`。超时 `PromoteError`。
    - `run(prefix, *, target=A)`：完成 = `check_promote(A)`。已在 A → ready；有 memory → Prefetch copy 后再核验；仅盘 → promote 等 memory 再 copy 再核验（LOCAL_DISK 不能当 copy 源，F7）。copy 任务 READY 不够。`QueryError` 当未就绪。库默认直调 Prefetch；intent 由 TaskEngine 注入闸路径（只挡 copy）。带 target 时 `timeout_s` 须够 copy（intent 常用 120s；默认 30s 偏紧）。
  - TaskEngine：`PromoteFlow.run(..., target=)`。计数规则是「每次 `GetReplicaList` 调用 +1」（`TryPushPromotionQueue` @0.3.11），与真实流量同池累计。
  - 前提：`promotion_on_hit` 开启 + DRAM 还没满到要驱逐的程度（内存紧张时 master 不批——提回来也马上被逐）+ 盘副本所在引擎在线
  - 触发必须用 `GetReplicaList`——`ExistKey` 触发不了（只授 lease、不计命中次数，`master_service.cpp:752-770` @0.3.11）；触发顺带授 lease（F11b 的副作用在此是正作用：提回期间防逐）
- **kvcm 主动路径二：读删写（重，确定性自搬）**——读盘副本数据 → `Remove` → `PutStart` 新建 DRAM 副本 → 写数据 → `PutEnd` → 校验
  - 为什么不能更省事：`PutStart` 对已存在 key 报 `OBJECT_ALREADY_EXISTS`（@0.3.11）；`UpsertStart` 对已有 key 是原位更新（Case B 复用现有 buffer 地址，`:1693` @0.3.11；main 注释同一行为——同 size 复用现有 buffer）——只剩盘副本时原位写的是盘 buffer，提不回 DRAM。所以必须 Remove 后重 put（Upsert 否决结论两版本成立）
  - client_id 问题同 §2 读删写（PutStart 传谁 UUID client_id 就是谁）；数据过 kvcm 本地（带宽）
  - 对比触发路径：不等计数、不管 DRAM 紧不紧张，**确定性**——「必须提回」的场景用它
- **池的主动 RPC 链（`PromotionAllocStart` → 搬运 → `NotifyPromotionSuccess`，`master_service.h:559-590` @0.3.11）kvcm 用不了**——必须先有 master 准入的在途任务（只由命中驱动产生）、只许盘副本登记 client 执行。这只是池通道的内部机制说明，不妨碍上面两条 kvcm 路径成立

### 副本所在 client 与引擎下线

- disk 副本的登记者 = 写盘的 client——写穿/写回两种模式下都是**引擎自己**（master 把 offload 任务派给源副本 seg 所在 client）
- 引擎进程死亡（心跳超时）后的连锁清理：master 的例行扫描发现「这个 client 心跳断了」→ 摘掉它名下的盘登记 → 它登记在盘上的副本一并清除（`CleanupStaleHandles` @0.3.11；main 由 client 过期分支做同样的事，引擎也可死前主动 `UnmountLocalDiskSegment` 摘登记）
- 引擎下线后，master 清掉登记在这个 client 名下的盘副本。盘上的文件还在。同一个机器上的 store 再启动时，`FileStorage::Init` 扫这些文件，用新的 `client_id` 调用 `NotifyOffloadSuccess` 重新登记（`file_storage.cpp` 的 `ScanMeta`）。这是新 client 把还在的文件再报上去，不是旧 `client_id` 回来。引擎不再启动，或者换一台机器来读，这条路接不上。见 §4
- 主线另有 `#2991` 的一条重连窗口：同一个 `client_id` 在变成 `OFFLINE`（默认活跃 10 秒 + 怀疑 20 秒）之前 `Ping` 或重新挂盘能回到 `ACTIVE`，登记还在。但它不搬字节，也不是「保留身份注册」

## §4 retain / release

### retain（源引擎下线后副本还在）

- **目标**：写入引擎消失后，它写进池里的 KV 仍可用。要保的是 KV 本身，不是「那块内存」——把内存里的 KV 转成别的载体（别的段、本机盘、共享文件系统）就算保住
- **副本生死**（E5 已闭环，F6b）
  - 内存副本跟着它所在的段。段属于哪个 client，那个 client 下线，这份内存副本被清
  - 本机盘副本跟着登记它的 client。登记者下线，这份盘副本被清
  - DFS 副本不挂任何 client（main）。下线清理不删它。用量到高水位之后，lease 过期且没 pin 的会被 `RunDfsEviction` 删
  - 已经 copy 或 move 到别的机器上的副本，跟着那台机器的段。源引擎下线不清它
- **为什么「引擎消失前」是关键**：段内存是匿名私有映射（hugepage 用 `mmap(MAP_PRIVATE | MAP_ANONYMOUS)`，普通路径用 `aligned_alloc`），不共享、不落盘，进程一退出字节就被内核回收。要保的是这些字节里的 KV，就必须在退出前把它们写到别的载体上；写到哪儿决定了走下面哪条路
- **四条可行路**（顺序与 main 的时序图一致：正式路径 → 过渡手段）
  - **DFS 副本**（main，正式路径①）
    - 不挂任何 client。下线清理的条件不覆盖它（`master_service.cpp:2965-2976`）
    - 描述里有 `file_path`。挂同一共享目录的机器按路径读。整机没了也能读
    - 这就是「把内存里的 KV 存到别的载体上」最直接的一条：写进共享文件系统，引擎死不死都不影响
    - 驱逐不是 lease 一过期就发生：DFS 容量用到高水位（默认 0.9，`shard_allocator.cpp` 的 `PrepareEvictionFromShard`）才开始按 LRU 挑，lease 没过期或有 pin 挡住的留下，降到低水位停。回收单位取决于分配器：默认 `shard`（切成 64 个固定分片，按分片回收）或可选 `bucket`（若干对象装进不可变桶文件，按整桶回收；桶里任一个受保护就整桶跳过）。另有分配失败时强制回收一个的路径（`TryRecoverDfsSpaceAfterAllocationFailure`）
    - 要留住就续租。完成看副本查询能看到这份 DFS 副本。DFS 的 `ScanMeta` 不支持，重启不会靠扫盘把 DFS 对象重新登记
    - 前提：部署共享文件系统
  - **move / copy 到还活着的段**（两版本，E5 已证实 move / 他机 copy；过渡①）
    - 目标是另一台确定后关的引擎的段
    - `move` 做完，副本所在 client 换成目标段的 client。`copy` 是多留一份，源还在
    - 必须在源进程还活着时做完。死后内存字节没了，复制任务派给原进程，原进程已经不在
    - **改 key 的 client_id 留不住数据**：改的是鉴权字段，副本还在原段上（F6b）
  - **kvcm 自己挂段挂盘，把副本搬到自己名下再落盘**（两版本都可行，远期确定路径；过渡②）
    - 为什么可行：副本生死只认「它挂在谁身上」——内存副本跟段、盘副本跟登记它的 client。kvcm 本来就是独立 client，把副本搬到 kvcm 的段上、写进 kvcm 的盘，副本就归 kvcm，引擎全灭照样在
    - 流程
      1. kvcm 启动时用带 `global_segment_size` 和 `enable_ssd_offload` 的 `setup()`，一次把 DRAM 段和本机盘挂上（与引擎同样的挂法，不需要运行时再挂）
      2. 把目标副本 `copy` 或 `move` 到 kvcm 自己的段（此时副本所在 client = kvcm）
      3. kvcm 的盘侧心跳取到 offload 任务，把这份本地内存副本写进自己的盘
      4. `NotifyOffloadSuccess` 登记盘副本。内部走 `AddReplicaForRetainedClient`：这个 client 还没 `OFFLINE` 时，给它登记一块 `LOCAL_DISK`（F1）
    - **第 4 步只是登记，不写盘**：`AddReplicaForRetainedClient` 通篇只做元数据——校验类型、找或建 key 的元数据、把副本记进去。它收到的 `LocalDiskDescriptor` 只有 `client_id / object_size / transport_endpoint` 三个字段，**没有 `file_path`**（那是 `DiskDescriptor` 的字段）。所以不能「先调它，再指望盘上有数据」，必须第 3 步先把文件写下去
    - 第 2 步就是「把内存里的 KV 存到别的载体上」：副本一旦进了 kvcm 的段，引擎这时死掉也不影响它
    - 为什么必须先有段：两条约束叠在一起
      - `FileStorage::OffloadObjects` 的源只认本机内存副本：`IsReplicaOnLocalMemory` 拿副本描述里的 `transport_endpoint` 和 `GetTransportEndpoint()` 比，不是自己就跳过（`client_service.cpp`）
      - offload 任务只派给源内存副本所在 seg 的 client：`PushOffloadingQueue` 入队后，`OffloadObjectHeartbeat` 按 `client_id` 从 `local_ssd_manager_.SetOffloadingAndTakePending` 取本 client 的队列
      - 两条合起来：副本不在 kvcm 的段上，kvcm 既拿不到字节、也收不到任务
    - 通道：不用补。绑定在 `setup()` 时就能把段和盘挂好——`global_segment_size` 挂 DRAM 段，`enable_ssd_offload` + `ssd_offload_path` 挂盘（`FileStorage::Init` 里调 `MountLocalDiskSegment`）。kvcm 只是要在自己的进程里跑一个带这两个参数的 `setup()`，属于 kvcm 启动配置，不需要额外封装
    - 效果：盘副本登记在 kvcm 名下，引擎全灭仍存活；也是远期「资源用满」的形态（§3 存储形态）
    - 代价：kvcm 机器要带盘、kvcm 自身变有状态；数据要经过 kvcm，kvcm 从此承担带宽与可用性责任——kvcm 不在了，这条兜底也就没了
  - **用旧 `client_id` 接管盘上的数据**（两版本都可行，过渡③；前提见下）
    - 场景：引擎死在原地、数据已经落在它自己的盘上，但没有第三方（kvcm）事先把副本收走。这时只能靠「冒充它」把盘上的东西接回来
    - 机制：`Client` 的 `client_id` 写死在构造里（`client_id_(generate_uuid())`，没有入参），所以**不用 `Client`**；直接用 public 的 `MasterClient(const UUID& client_id, ...)`，拿旧 id 建一个，之后所有 RPC 都以旧身份发出
    - 段怎么挂：用 `MasterClient::MountSegment(const Segment&)`，`Segment` 的 `id / name / base / size / te_endpoint / protocol / host_id` **全部由调用方填**。master 侧只校验非零和 Slab 对齐（`segment.cpp`），不校验 id 是不是它自己生成的
      - 所以段 id 可以照抄旧值，不需要用 `ReMountSegment`（那条才会拿 `ValidateRemountSegment` 逐字段比对已登记的值，新进程的 `base`/`te_endpoint` 通常对不上）
      - `base` 填新进程实际能访问的地址，自己 `RegisterLocalMemory` 进去即可；不要求和旧值相同
    - 盘副本怎么接回来：master 下线清理只摘登记、不删盘上文件。新进程起来后由 `FileStorage::Init` 扫盘（`ScanMeta`）再 `NotifyOffloadSuccess` 上报
      - `ScanMeta` 回调里做两件事：从存储后端扫出 key 和 size，把 `transport_endpoint` 填成**当前进程的** `local_rpc_addr_`，然后 `NotifyOffloadSuccess`（`file_storage.cpp` 的 `Init`）
      - 上报时会**更新已有 LOCAL_DISK 副本的 `transport_endpoint`**（`master_service.cpp` 里 `VisitReplicas` 分支），所以旧端点死了也能改指到新进程
      - 前提：盘上的文件必须是 mooncake 存储后端的布局（key→文件名规则由 `StorageBackendAdaptor` 决定），随手写的文件扫不出来
      - 而且 `AddReplicaForRetainedClient` 允许同一个 key 上**同一个 client_id 既有内存副本又有盘副本**：`replacing_existing` 只看有没有 LOCAL_DISK，有就只更新那个盘副本，不清别的
      - 顺带一条现成容错：`OffloadObjectHeartbeat` 收到 `SEGMENT_NOT_FOUND` 时，`FileStorage` 会自己重挂盘段、再触发 `ScanMeta` 重登记（`file_storage.cpp`）。master 重启或盘段丢了都走这条
    - 内存副本接不回来：字节在匿名私有内存里，进程死透就被内核回收。这条路救的是**已经落盘**的那部分
    - 参数不用猜：`/get_segments_detail` 返回 `segment_name / segment_id / client_id / base_address / size_bytes / te_endpoint / protocol`；`host_id` 默认取 `local_hostname` 去端口，也可用 `MOONCAKE_HOST_ID` 固定
    - 限制
      - 同一台机器、源进程已经死透。源进程还活着时抢同一个 `client_id` 就是两个进程争一份身份
      - 只能接回盘上的数据；没落盘的那部分等于丢了
    - 何时值得用：kvcm 不在场（没有第三方 client 事先收走副本）时，这是唯一能把死引擎盘上数据接回来的路
- **这些做法解不了 retain，或者有条件才算**
  - **只拿着旧 `client_id` 去 `Ping`（`#2991`，main）**
    - master 只认 `client_id`，不认是不是原来那个进程
    - 同一个 id 在变成 `OFFLINE` 之前 `Ping` 或重新挂盘，状态回到 `ACTIVE`，登记还在
    - 但光 `Ping` 不搬字节：内存段仍记着死进程里的基址和传输端点，本机盘登记仍指向原来的传输端点。要真的接回来，得按上面「用旧 `client_id` 接管盘上的数据」走「占住同一个 `client_id` 再用 `MountSegment` + `NotifyOffloadSuccess` 把盘上的东西接回来」
    - 窗口默认是活跃 10 秒加怀疑 20 秒。窗口内做上面那条才接得回来；窗口过后 worker 已经清掉这个 client 的内存副本和本机盘副本
  - **`BufferRegistrationAction::kRetained`**：一块外部内存的引用还没减到零，先别卸。不和 master 通信
  - **降到源引擎自己的盘，但没人接管**：master 会清这个 client 的盘副本登记，文件还在盘上。只有配合上面「用旧 `client_id` 接管」或让 kvcm 事先收走，数据才算接得回来；否则引擎不再启动、或换机器读，就断了
  - **`ReMountSegment` 单独用**：它走 `ValidateRemountSegment`，要求 `id / name / base / size / te_endpoint / protocol / host_id` 和已登记的值逐项一致。新进程的 `base` 和 `te_endpoint` 通常对不上，所以接管场景不走它，走 `MountSegment` 自己填参数
- **计划下线的编排**（归编排层，不在本操作范围内）
  - 本操作只保证「引擎消失时 KV 还在」；什么时候搬、搬到哪台、什么时候停引擎，是编排层的事
  - 编排层要用到的三个原语：`GracefulUnmountSegment`（`master_service.cpp:669` @0.3.11，给 N 毫秒宽限期再摘 seg，是迁移的时间窗保障）、`CreateDrainJob`（两版本同有，F7，master 后台把指定 seg 上的副本逐个迁走，带并发上限默认 4，排空后 seg 置 DRAINED，job 级可取消）、本文的四条 retain 路
  - 典型顺序：Router 摘流 → kvcm 迁 KV（四选一）→ 宽限期卸载 → 停引擎。具体步骤由编排层定
- **长期未命中副本**：demote 到 SSD（§3）；何时降、降哪些归策略层编排
- 与 D3 的边界：副本生命周期（TTL / READY 语义）归 D3；本节只定「key 的 client_id 下线」场景的机制组合

### release（主动释放）：定型

- **决策归属已闭环**（D1 §6）：router 提供会话生命周期线索 → 控制面决策执行 → 池驱逐兜底；三级 = 软释放（停保活）/ demote（降层）/ 主动 Remove（确认没人用）
- kvcm 是管理控制面，Remove 系 API **全部可用，按场景选用**（`master_service.h:440-464` @0.3.11）
  - `Remove(key)` / `BatchRemove(keys)`：按 key 精确删
  - `RemoveByRegex(pattern)`：模式批量删
    - key 的实际形态是 block hash 的十六进制串（如 `dc9fdff8…`）——同一 prompt 前缀的 key 是各自独立的 hash，字符串上没有公共部分，正则**匹配不了「同一前缀族」**
    - 有用的前提：key 带结构化前缀（P1 要求命名空间含 model_id/revision，如 `qwen3:v2:dc9fdff8…`）——此时 `qwen3:v2:.*` 一条删掉整个模型版本
    - 多模型安全性：池是多模型共享的，命名空间前缀就是隔离边界——kvcm 台账登记每把 key 的 (model_id, revision)，发 Remove 系操作前按台账校验目标 key 的模型归属，防跨模型误删；main 可进一步把模型映射为 tenant，获得 RPC 命名空间 + 配额 + 驱逐三重隔离（F13）
  - `RemoveAll()`：全池清空（运维重置）——main 改为异步：master 置标志、各 client 轮询 `PollRemoveAll` 自清 SSD（F13），完成时机以台账比对为准
  - `BatchReplicaClear(keys, client_id, seg)`：定点清副本——限 key 的 client_id 自调，另有 lease 未过期 skip、PROCESSING 免清两道门槛，seg 传空 = 删整 key（机制全图见 F6②）；引擎下线前自清理用；kvcm 调不动别人的 key
  - `EvictDiskReplica` / `BatchEvictDiskReplica`（两版本同有，F13③）：client 盘副本被逐后的**上报**通道。对 kvcm 有用的地方有两处：
    - `LOCAL_DISK` 限登记 client 本人。只有盘副本已经登记在 kvcm 名下时，kvcm 才能清自己的。现有通道卸不来引擎上的字节（§4），所以这不是现在的收尾工具
    - `DISK`（DFS 副本）不验 client_id——能清 DFS 副本；但语义是「驱逐上报」不是主动删除，误用它清副本是把「上报」当「命令」用，release 正式路径仍走 Remove 系
  - 公共参数 `force`：**只跳过 lease 检查**；`AllReplicas(fn_is_completed)` 和 copy/move 的 `replication_tasks` 仍无条件拒删（`OBJECT_HAS_REPLICATION_TASK` / `REPLICA_IS_NOT_READY`）。offload 不在 `BatchRemove` 的检查里，`EraseMetadata` 会清 `offloading_tasks` 并 `dec_refcnt`，是残余。
    - 仅「确认没人读」时用 force：lease 被跳过，读者若还在 RDMA 读，buffer 释放/复用会造成精度风险
    - 常规删除不用 force：被拒就等 lease 过期（测试床 11s）再删
- **kvcm 的 remove 只做全局删，不支持 target**：`BatchRemove` 按 key 删全部副本；`BatchReplicaClear` 需要 key 的 client_id（kvcm 一般不是写入者）且 active lease 会 skip，不能作为 kvcm 的按 target 删除通道。target 级删除要等池侧新增按 seg 删除的 RPC，不在 remove 上开参数。
- **收尾责任**：remove 后 kvcm 清自己台账 + 索引条目同步清（池副本删除事件通道缺失，D1 F10/F14；llm-d 幽灵条目同坑）

## §5 打散与链路

### 两个不同的场景

1. **打散**：引擎已经把 KV 写到某个 client 的 DRAM 了，kvcm 把不同 block 搬到不同 client。目标是**多个 client**。
2. **切片**：同一段前缀（ABCD）发到**一个** client，但传输中 AC 走链路 X、BD 走链路 Y。

关键差别：打散的目标是多个 client，切片的目标是一个 client；切片的分流发生在**目标 segment 内部的 buffer** 上。

| | 打散 | 切片 |
|---|---|---|
| 源 | 引擎已写好的 DRAM | 引擎已写好的 DRAM |
| 目标 | 多个 client（多个 seg） | **一个 client**（一个 seg） |
| 分流依据 | 选哪个 seg | 数据落在 seg 内哪个 buffer |
| 跟 protocol 的关系 | 无关（client 各自配了什么就是什么） | 直接依赖（必须多 protocol buffer） |
| 昇腾能做吗 | 能 | 不能（白名单不含 ascend/ub） |

### 例子：前缀 ABCD

**打散**：引擎把 ABCD 写到了 client-0 的 DRAM，kvcm 把 A、C 搬到 client-1、B、D 搬到 client-2。两个目标 client，读时两路并发。

```mermaid
flowchart LR
    S0["client-0 的 DRAM<br/>A B C D（引擎刚写完）"]
    S0 -->|"搬 A、C"| T1["client-1 的 DRAM<br/>A, C"]
    S0 -->|"搬 B、D"| T2["client-2 的 DRAM<br/>B, D"]
    T1 -.->|"读时并发"| E["引擎 HBM"]
    T2 -.->|"读时并发"| E
```

**切片**：ABCD 发到 client-1（**一个**目标），但 A、C 的数据走链路 X 写进 client-1 seg 里 protocol=X 的 buffer，B、D 走链路 Y 写进 protocol=Y 的 buffer。

```mermaid
flowchart LR
    S0["client-0 的 DRAM<br/>A B C D"]
    S0 -->|"A、C 走链路 X"| B1["client-1 seg<br/>buffer(protocol=X)<br/>地址区间 [a1, a2)"]
    S0 -->|"B、D 走链路 Y"| B2["client-1 seg<br/>buffer(protocol=Y)<br/>地址区间 [b1, b2)（与上一段不重叠）"]
```

目标只有一个 client，但它的 segment 里注册了两段**地址不重叠**的 buffer，分别在不同 protocol 上。AC 的数据落在 X 那段、BD 落在 Y 那段——**写进去就在那里，没有「先写 buffer 再搬进 DRAM」这一跳，buffer 就是目标内存**。

**这个能力的前提是「一个 segment 能注册多 protocol 的 buffer」**。`SegmentDesc` 在内存里 `protocol` 是逗号分隔字符串（`selectTransport` 用 `find(',')` 判断，`multi_transport.cpp:764`），编码成 JSON 时是数组（`transfer_metadata.cpp:501` 的 `protocolJSON`）；每个 buffer 带自己的 `protocol` 字段（`:472`）。

**前提二**：调用方要把 AC 和 BD 拆成不同 `TransferRequest`，因为 `selectTransport` 是「选一条」不是「切一刀」——一个 request 只路由到一条 transport。

**注意**：同一段地址重复注册多个 protocol 时，`selectTransport` 按固定优先级只留一条（`hylink` 5 > `hip`/`maca`/`musa`/`shm` 4 > `cxl` 3 > `rdma` 2 > `tcp` 1），**不会**把 AC 和 BD 拆开。要拆分必须靠地址不重叠的两段 buffer。

昇腾上做不到：多协议白名单（`transfer_metadata.cpp:526-534`）不含 `ascend`/`ub`，组合会直接报 `Unsupported multi-protocol combination`。

### 5.1 打散

#### 读侧已支持多源

引擎加载走 `mooncake_backend.py::get` → `store.batch_get_into_multi_buffers(keys, addrs, sizes)`。

`real_client.cpp::batch_get_into_multi_buffers_internal` 对每个 key 单独查元数据、单独选副本，把请求收进 `pending_transfers`，最后统一 `future.get()`（`client_service.cpp:1828`）。不同 key 可以来自不同机器，天然并发，不同 key 各走各的链路。

每个 key 只读一个副本，选哪个由 `SelectBestReplica`（`real_client.cpp:7572` → `replica_selection.h`）决定：

- 优先级：本地 MEMORY > 本地 NOF > 远程 MEMORY > 远程 NOF > LOCAL_DISK > DFS > DISK；
- 多个远程 MEMORY 副本时，默认取 master 返回的第一个；开 `MC_STORE_REPLICA_SCORING=1` 后走 `PickBestRemoteMemory` 按评分选，内置评分只看 protocol（rdma=0、tcp=1、未知=2）。

**同一 key 的多副本不会同时被读。** `FindFirstCompleteReplica` / `SelectBestReplica` 都是单选。

#### 写侧已支持 per-key 目标

`Client::Copy(key, targets)` → `CreateCopyTask(key, targets)`，`targets` 是 seg 名列表。kvcm 的 `create_copy_task(key, targets)`（`backends/mooncake/client.py:192`）逐 key 提交，每个 key 各自给 targets。

「key 0 去 segA、key 1 去 segB」在提交层已经支持，不需要改 Mooncake。move 同理（`create_move_task(key, source, target)`）。

引擎自己 put 时也可以用 `ReplicateConfig.preferred_segments`（`replica.h:114`），master 的 `Allocate` 优先从这些 seg 分配（`master_service.cpp:4716-4755`）。

#### 打散的收益边界

- 加载时间取各源的最大值，不是求和；前提是各源带宽接近、目标端能吃下多路；
- 目的 client 数超过目标端接收能力后不再加速；
- 池容量：`move` 打散不增加副本总数（源删、目标增，总数不变）；`copy` 打散会增加（每 key 多一份），按 copy 的代价算。

#### 打散跟 protocol 无关

打散只决定「哪个 block 去哪个 client」，不涉及链路的挑选。每个 client 的 protocol 是它在 `MountSegment` 时确定的属性，分配决策不需要看它。

链路的差别是打散的**副作用**而非目的：不同 client 可能配了不同 protocol，于是打散之后读的时候自然走了不同链路。但即使所有 client 都是 `ascend`，打散依然有效——收益来自多源并发，不是多链路。

#### 打散计划要带的输入

| 输入 | 从哪来 | 用途 |
|---|---|---|
| 前缀展开的 key 列表 | `keys_for_tokens` | 待分配的对象 |
| 候选目的 client | `InstanceDirectory` | 可选集合 |
| 每个 client 的剩余容量 | `query_segment`（copy 前已有准入检查） | 避免超卖 |

kvcm 看不到每链路当前负载：它只通过池的 RPC 拿容量事实，看不到 NIC 计数器或 TE 的传输队列。要按链路均衡就得从传输耗时反推（copy/promote 的 `_record_operation`），或由管理面注入权重——但那已经超出「打散」的范畴。

#### 打散只能落在已挂载的 client 上

目的 client 必须在池里挂过 segment，否则 `CreateCopyTask` 会因 `target_segment_not_mounted` 拒绝。已挂载集合由 `InstanceDirectory` 登记。

**一个 client 只提供一个可寻址名字。** 物理上 client 能挂多个 seg：`setup`（`real_client.cpp:1078`）和 `mountSegment`（`:1698`）都按 `GetTransportRegistrationLimit` 的 `split_limit` 拆块，每块各调一次 `MountSegmentAndGetId`。但 `segment.name = local_hostname_` 是硬编码（`client_service.cpp:3870`），而 `local_hostname` 在构造时定为 `host:port`（`real_client.cpp:955`、`:986`），进程内不变。

master 侧 `segment_id_by_name_` 是 `name → 单个 id`（`segment.cpp:268-269`），后挂覆盖前面的，`ReindexSegmentNameAfterRemoval`（`:505`）会在移除时把索引改指另一个同名块。状态检查（`IsSegmentAllocatable`、`GetClientIdBySegmentName`）只看这一个 id；但分配不走这张表——`allocation_strategy.h::allocateSingle` 取出该 name 下的全部 allocator 再挑一块，所以同名多块的容量是加在一起的。

补充：拆块只在 `split_limit` 有值时发生——`GetTransportRegistrationLimit` 只对 `ub`（`max_seg_size`）和 `efa`/`cxi`（`max_mr_size`）返回值，其余返回 `nullopt` 不拆。`ascend` 不走这个拆分，但 `ascend` + `ascend_agent_mode` 会另设 `split_limit`。

#### kvcm 要改的两处

**落点计划**。现在 `build_plan(keys, targets)`（`engines/vllm/keys.py:397`）按 `head_or_tp_rank` 分组，rank i 的 key → `targets[i]`，同一 rank 的所有 block 只能去同一个 seg。要按 key 打散需要多一个分组维度，输出 `[(key, seg)]`。

**实例段登记**。`InstanceDirectory`（`instances.py:21`，`locate` 在 `:42`）现在一个实例登记一组 seg（`register` 拒绝重复登记）。打散需要能取到多个候选 client 各自的 seg。

`--instance-segs` 的格式 `实例=seg0,seg1` 表达的是 rank 顺序，不表达分片，需相应扩展。

### 5.2 切片的实现机制

切片要求「一个目标 client，两条链路」。Mooncake 里的做法是**同一个 segment 注册多段地址不重叠、protocol 不同的 buffer**：

- `SegmentDesc.buffers` 是 buffer 列表，每个 buffer 带自己的 `protocol` 字段（`transfer_metadata.cpp:472` 的 `bufferJSON["protocol"] = buffer.protocol`）；
- 内存里 `SegmentDesc.protocol` 是逗号分隔字符串（`"rdma,hip"`），`selectTransport` 用 `find(',')` 判断是否多协议（`multi_transport.cpp:764`）；编码成 JSON 时是数组（`transfer_metadata.cpp:501` 的 `protocolJSON`）；
- 传输时 `MultiTransport::selectTransport`（`multi_transport.cpp:735`）按每个 `TransferRequest` 的 `target_offset` 落在哪个 buffer 的地址区间，选那个 buffer 的 protocol 对应 transport。

所以「ABCD 都发往 client-1，但 AC 走 X、BD 走 Y」的物理实现是：client-1 的 segment 里有两段地址不重叠的 buffer，一段注册在 protocol X、一段在 protocol Y；AC 的数据目标地址落在 X 那段，BD 落在 Y 那段。**写进去就在那里，buffer 就是目标内存**，没有后续搬运。

**前提**：调用方要把 AC 和 BD 拆成不同的 `TransferRequest`，因为 `selectTransport` 是「选一条」不是「切一刀」——一个 request 只路由到一条 transport，跨 buffer 的 request 不会被内部切开。

同一段地址重复注册多个 protocol 时，`selectTransport` 按固定优先级只留一条（`hylink` 5 > `hip`/`maca`/`musa`/`shm` 4 > `cxl` 3 > `rdma` 2 > `tcp` 1），**不会**按 block 拆开。所以切片必须靠地址不重叠的多段 buffer。

这条分支在 `#ifdef ENABLE_MULTI_PROTOCOL` 里，默认 **OFF**（`mooncake-common/common.cmake:195`）。

#### 昇腾做不到

`encodeSegmentDesc`（`transfer_metadata.cpp:515-538`）对多协议组合有白名单：

```cpp
if (proto != "cxl" && proto != "tcp" && proto != "rdma" &&
    proto != "hip" && proto != "hylink" && proto != "maca" &&
    proto != "musa" && proto != "shm") {
    is_multi_protocol = false;
}
```

不在白名单里的组合直接报 `Unsupported multi-protocol combination`。**`ascend` 和 `ub` 都不在白名单里**，所以昇腾上无法让一个 segment 同时注册多种 protocol 的 buffer——切片做不到。

这是昇腾侧的硬边界，不是设计取舍：要让同一目标同时用两条链路，得改 `encodeSegmentDesc` 的白名单和 `AscendDirectTransport` 的 per-buffer protocol 上报。

#### 打散和切片的区别（再强调一次）

| | 打散 | 切片 |
|---|---|---|
| 目标 | 多个 client，各一个 seg | **一个 client**，一个 seg |
| 分流靠 | 选不同的 seg | seg 内不同 protocol 的 buffer |
| 昇腾 | 能做 | 做不到 |

打散不需要多协议，只需要多个 client 各配一个协议——这个昇腾支持。切片需要**同一个** client 支持多协议，这个昇腾不支持。

#### 另一条路：双 TE 分离

`ASCEND_GLOBAL_RESOURCE_CONFIG` 的 `store` 子对象给 Store TE 和 P2P TE 配不同协议（`utils.cpp:130-139`），两类流量各走各的链路。这是两个独立 TE，各自单协议——不是一次传输内部分流，和切片不是一回事。

#### 不要用 layerwise 来分链路

`LayerPoolKey`（`layerwise/metadata.py:17`）虽然带 `layer_id`，但它只服务于非 `block_key` 的数据面——`_build_lookup_keys`（`layerwise/pool_worker.py:638`）调 `split_layers` 是给 GVA / MemCache 用的，`keys_for_tokens` 调 `expand_store_keys` 时不带 `include_layers`。

而 Mooncake 的 `use_layerwise=true` 走 `block_key`：`mooncake_layerwise.py::make_block_key` 的注释是「One object per stage-local layer stack」——**一个对象是整叠层，一层只是这个对象里的一段 range**。读走 `batch_get_into_multi_buffer_ranges`，get session 建立时选定一个副本（`real_client.cpp:6398` → `SelectSessionReplica`），之后每层都读它；session 要求 `replicas.size() == 1`，否则 `INVALID_REPLICA`（`real_client.cpp:6470`）。

所以「同一 block 的各层分到不同链路」在现有 `block_key` 布局上做不到，得先改对象布局。三分法见 [layerwise-taxonomy.md](../../docs/research/vllm-ascend/layerwise-taxonomy.md)。

### 5.3 链路为什么不能在读路径上按请求选

- `TransferSubmitter::submitTransfer` 调 `engine_.submitTransfer(batch_id, requests)`（`transfer_task.cpp:1232`），走 `MultiTransport::submitTransfer` → `selectTransports` → `selectTransport`，只看目标 segment 声明的 protocol 和 buffer 覆盖关系；
- `mp_submitTransfer` 能按调用方指定的 proto 选 transport（`multi_transport.cpp:323` → `mp_selectTransport`），但 **store 侧完全不用它**（`mooncake-store/src/` 里零引用）；
- `TransferRequest::transport_hint`（`transport.h:73`）注释写明 **TENT only**，classic TE 忽略。

### 不做

- 同一 client 的 segment 内按 block 分链路（切片需要多 protocol buffer，昇腾白名单不含 `ascend`/`ub`）；
- 用 layerwise 的 `layer_id` 分链路（`block_key` 是整叠层一个对象，读侧 session 锁单副本）；
- 运行时切换某个 client 的链路（协议在 `MountSegment` 时定）；
- 按请求指定链路（store 读路径不走 `mp_submitTransfer`，`transport_hint` 只对 TENT 生效）；
- 跨介质打散（copy/move 只在 DRAM seg 之间，SSD/DFS 不参与）。
