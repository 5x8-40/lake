---
cursor:
  subagentId: "bc-9be89475-261d-5090-874c-e15bc240f48c"
---
# D8c：共享池前缀与位置索引（评审稿）

## 1. 问题与边界

同一个前缀的 KV 可能分散在几台机器上。Router 选实例时要知道两件事：每个候选的目标 DRAM 从头连续命中多少 token？池里哪些切片能补上它的缺口？

KVCM 管理面用一张**以链式块哈希为键、以各切片的位置位图为值**的内存表回答。控制面只给选中的实例预热。位置会随驱逐变化，引擎读取时仍由 Mooncake Store 校验。HBM 由引擎管理。

基线为 Mooncake `v0.3.13.post1`，Store 和 Conductor 均零修改。首轮约 8 个实例，共用一个池和 `default` 租户。只处理 vLLM-Ascend 单模型、固定 TP、非逐层单组全注意力的满块。

## 2. 为什么用哈希表

vLLM 用上一个块的摘要和当前块的 token 计算新摘要。因此同一段 token 接在不同上文后，查的是不同的键。请求已经给出了前缀顺序；池事件却只给单个对象名，从中能取出摘要，推不出父节点。**查询要沿请求顺序走，更新要能直接找到任意一块。**

设表里有 `N` 个逻辑块，每块有 `F` 个物理切片，请求有 `n` 个满块。下表比较已有摘要链时定位记录的成本，暂不计检查切片和输出。

| 结构 | 查一条前缀 | 插入或删除一块 | 空间和并发 |
|---|---|---|---|
| 链式摘要哈希表 | 平均 `O(n)`，每块一次点查 | 平均 `O(1)`，中间块可独立删除 | 每个摘要一条记录，另付桶和空槽开销。按摘要分片，同一长前缀的不同块能分散写入 |
| 块级 Trie / Radix Tree | 子节点用哈希表时平均 `O(n)` | 已知路径时走到深度 `d` 要 `O(d)`；只有摘要时还需反向表或补齐父链 | 可压缩单分支路径，但逐块位置仍要保留。分裂、合并要协调父子节点，公共前缀集中在树顶 |
| B 树（按摘要排序） | `n` 次点查，`O(n log_m N)` 次节点访问，`m` 为扇出 | `O(log_m N)` 次节点访问，可能分裂或合并 | 节点有序，需预留空间；可按键范围分片，分裂时需更新上层 |

相邻块的摘要在排序后并不相邻，B 树的范围扫描帮不上忙。如果要按分支枚举所有后缀，Radix Tree 才能省去额外工作。现在即使中间块丢了，后续块仍可能有副本，查询还要逐块给出差集。哈希表就够了。

### 按实例拆表，还是全池共用一张表？

按实例拆表，处理**实例失效**很简单：重启时直接丢掉它的表，其他实例不用重验，容量配额和淘汰也各自独立。若池里有 `C` 个实例，每块平均有 `R` 个实例持有至少一片，单表只记本实例持有的块，平均约 `N × R / C` 条。

首轮 8 个实例经常要一起比较，**同一池、同一 `layout_id` 共用一张表，按摘要分片**。

- **查询。** 比较 `C` 个候选，拆表每块要查 `C` 次，再汇总各处的切片。共用表只查一次。对每个 `Slice`，`present` 给出已有该片的实例；若池内有可用 DRAM，`候选位图 & known & ~present` 就是能补这片的实例。`GET /batch_query_keys` 也按物理键一次返回全池副本位置，正好对应一条切片记录。
- **内存。** 拆表合计约 `R × N` 份键、块头和哈希槽，共用表只存 `N` 份。每个实例在每个切片上只占 2 bit（`known`、`present` 各一位），64 个实例以内无需扩容位图。公共前缀和热块在多处留有副本时，省下的重复记录最明显。
- **并发。** 例如按摘要分 64 片，每片独立加锁，摘要均匀时每片约 `N / 64` 条。比按 8 个实例分锁更细，记录分布也不受各实例持有量偏差影响。单个热键仍落在同一片。

代价是单独清除一个实例的位置要扫 `O(NF)` 个切片。首轮在目录换版时用 `O(1)` 的指针切换让旧表整体失效，其他实例也要重新定位。若实例很多、前缀复用少，又无需跨实例求精确差集，按实例拆表更合适。不同池或不同布局（模型、块长、TP）始终分表。

## 3. 一条记录存什么

### 3.1 从 token 到物理键

按 `layout_id` 分表，表内只存 32 字节摘要。`layout_id` 是池、租户、模型及版本、块长 `B`、哈希配置、TP、`put_step` 和物理键模板等配置的 SHA-256。地址变化只更新实例目录。

1. `IndexLayout.hash_chain` 按 vLLM 0.30.0 的 `hash_block_tokens` 生成满块摘要（SHA-256、pickle 协议 5、`extra_keys=None`）。引擎未设 `PYTHONHASHSEED` 时，`hash_seed` 默认 `"vllm-none-hash"`；引擎显式设为 `0` 时，索引填字符串 `"0"`。索引不读取自身进程的环境变量。首块父摘要为种子的 pickle 字节的 SHA-256。不足 `B` 个 token 的尾块留给引擎。
2. `IndexLayout.physical_key` 按 `head_or_tp_rank` 顺序生成 `F = TP / put_step` 个物理键，`put_step` 须整除 TP。vLLM-Ascend 0.30.0 默认 `with_pcp=false`，旧模板含 `@pcp:0` 时设为 `true`。反解事件时重新编码核对原键。种子和模板都参与 `layout_id`，变更后需重启索引并同步 Router 指纹。
3. 实例目录把稳定槽号 `i` 映射到实例 ID、进程代次和有序段列表。`build_plan` 给出切片 `r` 在实例 `i` 的目标段。只有副本端点与该段匹配才算本机，同一台机器上的其他段也可能是复制来源。

### 3.2 表的布局

下面按紧凑数组估算字节数，`F` 由表配置给出。一个切片对应一个物理键，一次 Admin 查询可返回这个键的所有副本。

```text
struct Key {
    byte[32] digest;       // 32 B  完整的链式块摘要
}
struct Value {
    uint64 entry_id;       //  8 B  每次新建分配新编号，区分同键删后重建
    uint64 view_id;        //  8 B  本进程的 Master、目录和订阅版本
    uint8  referenced;     //  1 B  CLOCK 最近访问标记
    byte[7] padding;       //  7 B  对齐
    Slice[F] slices;       // 40 × F B，数组下标就是切片号
}
struct Slice {
    uint64 known;          //  8 B  哪些实例的目标段已查清
    uint64 present;        //  8 B  哪些实例的目标段有此片
    uint64 revision;       //  8 B  本地修订号，过滤迟到的查询结果
    uint64 expires_at_ms;  //  8 B  按单调时钟计算的过期时间
    uint8  pool_dram;      //  1 B  池内任一可用 DRAM：未知、无、有
    uint8  media;          //  1 B  独立标记 disk、local_disk、NoF
    byte[6] padding;       //  6 B  对齐
}
```

`known` 和 `present` 的第 `i` 位描述同一个目标。`(0,0)` 是未知，`(1,0)` 是查过且缺失，`(1,1)` 是查过且存在；`present` 始终是 `known` 的子集。尚未定位、过期、目录版本不符都按未知处理。

为什么还要 `pool_dram`？副本可以在候选之外的已登记源段。即使所有目标位都是 0，这一片也可能复制得过来。反过来，只有归属不明的端点时，来源仍是未知。盘和 NoF 与 DRAM 可以共存，单独记录介质才能区分“仅在盘上”和“确实缺片”。

### 3.3 容量、并发和扩展

- **实例与布局。** 位图按目录槽号编码，和本次候选顺序无关。从 8 扩到 64 个实例只改目录；再扩大可把两个位图换成等长的 64 位字数组。多模型、异构 TP 分别建表，各用自己的 `F` 和端点映射。若物理键无法辨别两个模型版本，还要先隔离池命名空间。
- **介质与回收。** 新介质只需报告池内是否存在时，在 `media` 中分配一位；要按实例判断位置时再单独配位图。`referenced` 只影响 CLOCK 回收顺序，更换淘汰策略不改变位置判断。
- **内存。** 键和记录净荷占 `N × (56 + 40F)` 字节。`F=8` 时一块 376 B，100 万块约 359 MiB，双份约 717 MiB。实际 RSS 还包括 Python 对象、哈希桶、分配器、队列和网络缓冲，见 §8。

## 4. Conductor 能复用到哪一步

`v0.3.13.post1` 只有 Conductor 设计文档。`v0.3.14` 已有 C++ 服务、注册和查询接口，也能解析 vLLM-Ascend 复合键。把它的索引简写成 `unordered_map<uint64_t, MediaOwners>`，对应源码 `ContextState::blocks` 的实际类型是 `unordered_map<ProjectedPrefix, BlockPresence>`。

| 对照项 | Conductor v0.3.14 | KVCM 取舍 |
|---|---|---|
| 键和查找 | `FillProjectedHash` 取 vLLM 摘要低 64 位；`PrefixCacheTable::Query` 沿链查表，遇缺块停止推进对应游标 | 沿用顺序点查。保留完整摘要，避免短键碰撞，也能重建物理键 |
| 持有者 | `kCpuShare` 只要 `cpu_share_owners` 非空就算共享命中。`cpu_local_owners` 来自引擎，和池内目标段是两套信息 | `known/present` 逐片记录目标段，`pool_dram` 单独回答共享命中 |
| 完整性 | 有实例和 DP rank 的统计，缺少按指定 TP 布局逐片检查目标段的字段 | 每块检查 `F` 片，既能判断齐全，也能列出缺哪几片 |
| 失效 | 持有者集合增删，缺少目标段的三态和有效期；Store 事件不标明落点，也可能漏掉单副本驱逐 | 查 Admin 补位置，保留未知和过期时间 |
| 淘汰 | `write_order` 按最近写入顺序淘汰，查询不刷新；只写一次的热门系统提示会先被淘汰 | CLOCK 给经常读取的块保留机会 |

直接接升级版的查询结果也推不出每个目标的缺片。若把切片和目标段加入 `BlockPresence`，就要维护定制版 Conductor。因此只借用查表方法，位置表放在 KVCM。

## 5. 索引内核

`index/table.py` 持有表和目录，`index/matcher.py` 对读出的块做集合运算。内核只暴露以下六个原语，调用方拿不到可写引用。操作先固定布局对应的视图，按摘要找到分片，在锁内校验版本和下标再写入。视图切换单独处理。

### 5.1 建槽、更新和删除

#### `TouchUnknown(layout_id, digest, slice_idx, view_id) → ticket`
没有记录时分配新的 `entry_id`，全部 `F` 片初始化为未知，修订号为 0；空间不足返回错误。已有记录只置访问标记，保留位置、修订号和有效期。返回指定片的 `ticket = (view_id, entry_id, expected_revision)`。新写事件用 `stored=True`，在同一把锁内建槽、整片失效、递增修订号并返回新 `ticket`。

#### `ApplySliceSnapshot(layout_id, digest, slice_idx, ticket, snapshot) → applied | stale`
这是唯一能确认位置的写入口。适配层按物理键绑定切片号和 `ticket`。锁内比较当前视图、记录编号和该片修订号。任一不符或记录已回收，返回 `stale`，不建槽。全部匹配时由内核根据 `snapshot` 生成并一次替换该片的两张位图、池内状态、介质和到期时间，`revision += 1`。

| 单个物理键的核验结果 | 写入内容 |
|---|---|
| 成功且副本列表完整，端点可核对 | `known` 覆盖目录中所有有效目标，`present` 只含目标段实际持有者。按全部可用源段计算 `pool_dram`，盘和 NoF 单列 |
| 明确返回 `OBJECT_NOT_FOUND` | 负观测用较短的 TTL：有效目标均已知，`present=0`、`pool_dram=无`、`media=0` |
| 漏键、部分错误、超时、`REPLICA_IS_NOT_READY` 或端点不明 | 两张位图和介质清零，`pool_dram=未知`。超时也按原 `ticket` 提交，迟到的成功回复因修订号变化失效 |

`snapshot` 包含逐键结果、端点和介质列表、请求发出时的本地单调时钟值。TTL 从发出时起算，超时或已过期的回复按未知处理。一次批查逐键提交，HTTP 成功不代表每个键都有结果。

#### `InvalidateSlice(layout_id, digest, slice_idx, view_id, target_slot?)`
只处理已有记录。省略目标时，整片位置和介质改为未知，到期时间清零；指定目标时，只清 `known` 和 `present` 对应的位，保留其他目标、介质和原到期时间。两种操作都在原修订号上加一，即使原来已是未知，也要挡住在途回复。

局部撤销后，若 `present` 还有置位，池内仍有来源。若刚清掉最后一个已知持有者，`pool_dram` 降为未知：表里没存额外源段清单，无法证明另有副本。若该槽原本就未置 `present`，撤销它不影响独立的池内判断。

#### `SwitchView(layout_id, new_view_id, new_directory)`
先在锁外准备不可变目录和空表，再以 `O(1)` 原子替换该布局的视图指针，只接受更高的版本。旧记录和旧请求同时失效。在途操作持有的旧表与新表隔离，最后一个引用释放后后台回收。

#### `Evict(shard_id, budget) → 回收块数`
`shard_id` 属于当前布局和视图，`budget` 限制检查的槽数。优先回收所有切片都过期或未知的块，其余按 CLOCK 扫描：遇到访问标记就清位跳过，否则回收。只释放索引内存，Store 副本不变。同键重建时 `entry_id` 单调递增，旧回包即使修订号相同也写不进来。

### 5.2 `Query(layout_id, seq_hashes, candidates, now_ms, *, include_ranges=True)`
固定当前视图，按本进程的单调时钟 `now_ms` 过滤记录。每块点查一次，未建槽、`view_id` 不符或 `now_ms ≥ expires_at_ms` 的片按未知算。

借鉴 Conductor `PrefixCacheTable::Query` 的连续游标，用两个 64 位实例掩码表示从头至今仍然连续的候选。初始只包含代次匹配的槽。每块先检查池中是否每片都有 DRAM；齐全时，`active_local &= 所有片 present 的交集`，`active_fillable &= 所有片 known 的交集`。后者成立是因为已知缺片的目标可从池中补齐，未知位置则不能算可补。候选第一次退出时记录当前块起点，未退出的取池前缀长度。

仅长度模式（`include_ranges=false`）在池首次缺片时结束；即使所有候选提前退出，也要继续算池前缀。每个候选在两个掩码中各退出至多一次，扫描 `k` 块的匹配成本为 `O(k × F + C)`。默认完整模式继续逐块生成区间，最坏 `O(n × F × C)`，中间断开不影响后续差集。

设 `U` 为全部 `F` 片，`P`、`D` 分别为池内确认有、确认无可用 DRAM 的片，`M` 为有盘或 NoF 的片。对每个候选，`L` 为目标已有的片，`A` 为确认目标缺失的片。每块计算：

```text
remote     = A ∩ P                         # 本机缺，别处有 DRAM
media_only = A ∩ D ∩ M                     # 仅盘或 NoF
missing    = (A ∩ D) − M                   # 确认无可用副本
unknown    = U − (L ∪ remote ∪ media_only ∪ missing)
```

从头分别检查 `P = U`、`L = U`、`L ∪ remote = U`，每满足一块就给 `pool_prefix_tokens`、`local_prefix_tokens`、`fillable_prefix_tokens` 中对应的长度加 `B`。某项第一次不满足后停止累计该项，后续块仍输出 `ranges`。空请求返回零长度和空区间。

例如每块 128 个 token、两片，只有甲、乙两个实例，位置均已查清：

| 块号 | 片 0 在 | 片 1 在 | 甲要补 | 乙要补 |
|---|---|---|---|---|
| 0 | 甲 | 甲 | 无 | 两片 |
| 1 | 甲 | 乙 | 片 1 | 片 0 |
| 2 | 甲 | 甲 | 无 | 两片 |

池里能拼齐 384 个 token。甲连续命中 128，乙为 0。选甲只需补 `[1,2)` 的 `0x2`，用两段长度相减会把第 2 块也算进去。

### 5.3 一致性不变量

- **状态。** `present ⊆ known`，`present ≠ 0` 推出 `pool_dram=有`。逐候选五类切片两两互斥、并集为 `U`，始终有 `local ≤ fillable ≤ pool ≤ nB`。
- **并发。** 同块的 `F` 片在同一分片锁下串行写。读时锁内复制一整块，锁外计算。跨块不保证同一时刻的快照。返回前复查视图和所用观测的最早到期时间，换版或过期就丢弃结果。访问不续期。
- **乱序。** 同一片、同一 `ticket` 的比较并交换（CAS）至多成功一次。修订号隔开更新和撤销，记录编号隔开同键重建，视图版本隔开主节点或目录变更。这三个值只在本副本内比较。

**与 Store 的一致性。** 单副本驱逐可能没有事件，核验后到实际读取前也可能再次驱逐。读 miss 先撤销相关位置，限速抽查刷新热片。对位置稳定且持续核验成功的键，索引与 Store 最终一致；其余键在 TTL 到期后退回未知。消费时由 Store 和引擎检查副本、租约和实际读取结果。

## 6. 内核与调用方的边界

| 边界 | 职责 |
|---|---|
| 输入适配层 → 内核 | 解析原键、核对目录、调度后台查询。位置变化只通过写原语提交 |
| 内核 → Router | 只读接口返回长度与差集。Router 负责打分、选路、切备和直通 |
| Router → KVCM 控制面 | 选定实例后才提交预热意图。复制、任务恢复和 READY 属于执行层 |
| 索引副本（默认双热） | 各自订阅、各存全表。`limits.replicas` 填共享全池核验预算的进程总数，`inflight` 至少等于该数。选路新增同步 Master 查询为 0 |

### 6.1 输入适配

`engines/vllm/keys.py` 和 `instances.py` 负责物理键反解、段反查和实例代次校验。`index/reconcile.py` 按物理键合并首次定位与热点抽查，限速批查。每份索引同键只保留一次有效核验，发出前用 `TouchUnknown` 取当前修订号。在途有变更则完成后重查。旧订阅回调沿用旧视图编号。

| 输入 | 对应原语 |
|---|---|
| Master ZMQ `stored` / `removed` | 开启事件并保留 `object_key`。`stored` 用 `TouchUnknown(..., stored=True)` 原子撤销旧位置并排队定位；`removed` 只做整片 `InvalidateSlice` |
| Router 异步热键样本、KVCM READY | `TouchUnknown`。`api/events.py` 补发的 READY 若只有短摘要，用完整 token 重算。它没有可与 Master 比较的版本号，只提高核验优先级，不置 `present` |
| 引擎实际读 miss | 能定位到目标代次和切片时 `InvalidateSlice(..., target_slot)`，随后复查。请求级超时只提供抽查线索 |
| Admin `GET /batch_query_keys` | `backends/mooncake/admin_main.py` 解析逐键结果，适配层调用 `ApplySliceSnapshot`。只读核验不续租、不触发 SSD 晋升 |
| 目录换版、Master 切主或事件断档 | 暂停使用旧视图，核对主身份、Admin/PUB 地址和段映射，`SwitchView` 后从热键恢复 |
| 分片空间不足 | 内核调用 `Evict`，按预算回收。首次定位排不上队的片仍是未知 |

### 6.2 只读接口与路由

`api/index_http.py` 提供两个 JSON POST 入口。`/query` 在表外把 token 转成摘要链；`/query_by_hash` 接收从首块开始的完整摘要，每项 64 个十六进制字符。两种模式均先校验全部输入。仅长度的 `/query` 按需生成摘要，首批 8 块，随后倍增至每批最多 512 块，早停后不再计算下一批。热键抽样仅提交实际扫描的摘要。响应中的 `master_epoch` 和 `directory_epoch` 来自查询固定的目录，跨进程不比较本地 `view_id`。

```text
请求：{decision_id, layout_id, candidates: [{instance_id, generation}], include_ranges?: bool,
       token_ids: int[] 或 seq_hashes: hex[]}
响应：{decision_id, layout_id, master_epoch, directory_epoch, block_size, slice_count,
       pool_prefix_tokens, candidates: [{instance_id, generation, status,
       local_prefix_tokens, fillable_prefix_tokens, ranges: [{start, end,
       remote, unknown, missing, media_only, disk, local_disk, nof}]}]}
```

候选按请求顺序返回，代次不符时 `status=generation_mismatch`，该候选全未知；正常为 `ok`。`ranges` 合并掩码相同的相邻块，区间 `[start,end)` 从 0 开始。十六进制掩码的最低位是切片 0。后三个介质掩码独立于位置分类。`include_ranges` 省略或为 `true` 时返回完整差集；为 `false` 时每个候选的 `ranges` 固定为 `[]`，表示未请求差集，不能据此判定无需预热。

Router 在总计 3 ms 内查首选，必要时切一次备。只用符合当前决策、布局、主身份和目录版本的一份结果。超时或两份都不可用时，按健康和负载直通，跳过预热。

## 7. 下游配套接口与改造

1. **提交。** Router 直接下发推理，只为选中目标取 `fillable_prefix_tokens` 范围内的 `remote`。差集非空且有原始 token 时，异步调用 `kvcm_intent.proto` 新增的 `SubmitIndexHint`，携带决策号、布局和版本、目标代次、从头开始的可补前缀及缺片区间。`task_engine.py` 按决策去重。
2. **复制。** `flows/promote.py` 的 `PromoteFlow` 新增 DRAM-only 分支。重新检查版本、来源和目标，只复制提示中仍缺的片；新缺片超出提示或来源已失效时放弃本次意图。整个目标前缀核验通过才发 READY。
3. **恢复。** `backends/mooncake/backend.py` 的 `rebuild()` 目前按完整计划核对任务数，会跳过只补一片的任务。`ledger.py` 新记录保存计划版本、布局、目标代次、预期提交序号和实际任务号，按子集恢复跟踪，按完整前缀验收。提交不全先查状态；旧记录沿用原规则。

**验证重点。** 用部署镜像写出的真实键校验正反转换，按逐片集合核对两种查询。让旧回复分别晚于读 miss、同键重建和视图切换，检查三次 CAS 均返回 `stale`。再测差集提交中途重启和双副本断连，排查重复复制与误报 READY。

8 实例下用同一批请求比较无索引、只选路、选路加预热。记录查询 P99、旁路率、未知率、RSS、Master 前台 P99，以及计入预热后的跨机字节和 TTFT，判断复制是否值得。

## 8. Kunpeng 920 实机核验

**键格式已对齐，真实 Master 事件仍待联调。** Python 服务单并发满足 3 ms 预算；8 个进程分担 8 并发，最快的仅长度查询 P99 仍为 3.84 ms。

### 8.1 镜像与协议

在 `mxllm-dev` 的纯 CPU 容器中核验，CPython 3.12.12，vLLM 和 vLLM-Ascend 均为 0.30.0。镜像内 Mooncake 源码为 `6041a609`，与 §1 的目标版本分开记录。

- **键。** `aea2a05` 把首块种子写死为 `"0"`，物理键多了 `@pcp:0`。`21854b5e` 改用 §3.1 的默认值 `"vllm-none-hash"` 和 `with_pcp=false`。设 `VLLM_PLUGINS=ascend` 后，`tests/test_vllm_keys.py` 20/20 通过，含 `test_upstream_parity`。用 `range(256)`、块长 128、TP 4、`put_step=2`，分别在未设 `PYTHONHASHSEED` 和显式设为 `0` 时比对：两块摘要、每块两片物理键及反解往返均与上游逐字节一致。
- **Admin。** 索引用的 `GET /batch_query_keys`、`GET /get_segments_detail` 均可用，所需字段全部兼容。纯 CPU 跑通了真实 Master 返回 `OBJECT_NOT_FOUND` → 对账写入短期负观测 → `/query` 返回 `missing`。该镜像的传输客户端依赖 NPU，DRAM 命中响应按源码核对，未实写副本。
- **事件。** 预编译 `mooncake_master` 没有 ZMQ 发布器，传 `--enable_kv_events=true` 后仍是 `enabled=false`。安装 `libzmq` 开发包，以 `-DENABLE_KV_EVENTS=ON` 重编，无需改源码。启动时打开事件并保留 `object_key`，用 `GET /kv_events/status` 检查开关和发布计数。

### 8.2 吞吐和尾延迟

客户端与服务端各用独立进程，HTTP/1.1 长连接。每份表预填 100 万块 × 8 切片，64 个分片；每请求 32 块（4,096 token）× 8 候选，池内全命中。下表为客户端往返 P99，单位 ms，每格按「仅长度 / 完整差集」排列。

| 版本 | 索引进程 | 并发 | `/query_by_hash` | `/query` |
|---|---:|---:|---:|---:|
| `aea2a05` 初测 | 1 | 1 | 0.82 / 1.50 | 1.44 / 2.00 |
| `aea2a05` 初测 | 1 | 8 | 9.20 / 20.93 | 17.18 / 28.37 |
| `21854b5e` 复测 | 1 | 1 | 0.84 / 1.46 | 1.21 / 1.80 |
| `21854b5e` 复测 | 1 | 8 | 9.77 / 21.46 | 14.23 / 26.11 |
| `21854b5e` 复测 | 8 | 8 | 3.84 / 75.25 | 4.51 / 7.79 |
| `21854b5e` 复测 | 8 | 16 | 6.35 / 114.39 | 7.07 / 13.18 |

**内存。** 初测单进程 RSS 净增 521.7 MiB（547 B/块），总计 554.4 MiB。复测单进程 555.7 MiB，4、8 进程各持全表，合计 2.17、4.34 GiB。

**单进程。** `/query` 换用 `msgspec` 的 C 层校验，4,096 个 token 的校验均值从 0.301 降至 0.071 ms（约 −76%）。单核主要开销还包括 Python 匹配循环（0.31–0.81 ms）和标准库 HTTP 帧处理（0.37–0.40 ms）。初测从 4 到 8、16 并发，吞吐基本不变；8 并发插桩估算，GIL 和线程调度等待约占处理时间的 85%–92%，分片锁累计等待 P99 仅 0.02–0.03 ms（低于 0.3%）。继续加分片作用有限。

**多进程。** 8 个进程、8 并发时，仅长度 `/query_by_hash` 达 4,568 QPS（16 并发 6,863），P50/P95/P99 为 1.66/2.91/3.84 ms；`/query` 达 4,079 QPS，P99 为 4.51 ms。各客户端独立轮询，不看在途数，多个请求仍可能同时排到一个进程。可用按最少在途请求分流做对照。

**完整差集的尖刺。** 每次构造数百个 Python 容器，增加触发 Gen-2 循环 GC 的机会。20 万块时主动 `gc.collect(2)` 停顿 57.25 ms，`gc.freeze()` 后为 0.01 ms。全代回收会暂停进程内的 Python 线程，能解释表中 75–114 ms 量级的长尾。冻结实验针对整个对象图，不能单独归因于 `rows` 字典；复测应把 GC 起止时间与慢请求对齐，并分别检查分片表和 CLOCK 队列的跟踪状态。

## 9. 查询热路径原生化

`21854b5e` 的独立服务共 1,451 行 Python，含 `api/index_http.py` 的 190 行。原生内核对应 `table.py` 331 行、`matcher.py` 166 行及共享模块 `keys.py` 的 27 行摘要链逻辑，合计 524 行。仓内已有 Rust 工作区；C++ 扩展可参考 `native/empty_soft_pin.cpp` 的 pybind11 绑定和 `gil_scoped_release`，索引无需链接 Mooncake 动态库。

| 方案 | 实现边界 | 预计改写及新增行数（含绑定、构建、测试） |
|---|---|---:|
| A：原生内核 | C++ 或 Rust 扩展持有分片表、CLOCK 和视图，实现六个原语、位图匹配、差集及与 pickle 5 逐字节一致的链式散列。一次查询只跨一次语言边界，计算时释放 GIL | 1,400–2,400 |
| B：内核加同进程原生 HTTP | 在 A 上接管两个 POST 入口，从读请求、校验 JSON 到编码响应全程不取 GIL、不分配 Python 对象。ZMQ、Admin 和对账留在 Python，热键样本经有界队列异步回传 | 2,200–3,700，含 A |

A 把查表循环和常驻索引容器移出 Python，循环 GC 不再遍历这些原生结构；HTTP 帧、结果对象和进出 GIL 的开销仍在。B 让多个查询线程共用一张表，验收目标为百万块单进程 RSS 约 550 MiB，8、16 并发下两种接口、两种模式的 P99 均低于 3 ms。

**推进顺序。** 先合入 Python 首版作为对照，重编 Master，跑通真实写入、事件、定位、查询和移除。按 B 划边界分两步交付：先用现有测试逐字段对照 A，覆盖双种子、TTL、迟到回复和换表；再接原生 HTTP，带事件和核验负载重跑 §8.2，分别看 P99、RSS 和 Master 开销。

## 参考

- [KVCM：共享池索引调研](../../docs/research/kvcm-shared-pool-index-research.md)
- [KVCM：索引故障推演](../../docs/research/kvcm-index-resilience.md)
- [Mooncake v0.3.14：Conductor 表结构](https://github.com/kvcache-ai/Mooncake/blob/v0.3.14/mooncake-conductor/include/conductor/prefixindex/prefix_indexer.h)
- [Mooncake v0.3.14：Conductor 查询与淘汰](https://github.com/kvcache-ai/Mooncake/blob/v0.3.14/mooncake-conductor/src/prefixindex/prefix_indexer.cpp)
