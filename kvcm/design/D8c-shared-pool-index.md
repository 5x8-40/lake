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

- **查询。** 比较 `C` 个候选，拆表每块要查 `C` 次，再汇总各处的切片。共用表只查一次。对每个 `Slice`，`present` 给出已有该片的实例；若池内有可用 DRAM，`候选位图 & known & ~present` 就是能补这片的实例。`GET /batch_query_keys` 也按物理键一次返回全池副本位置，可以直接更新这一行。
- **内存。** 拆表合计约 `R × N` 份键、块头和哈希槽，共用表只存 `N` 份。每个实例在每个切片上只占 2 bit（`known`、`present` 各一位），64 个实例以内无需扩容位图。公共前缀和热块在多处留有副本时，省下的重复记录最明显。
- **并发。** 例如按摘要分 64 片，每片独立加锁，摘要均匀时每片约 `N / 64` 条。比按 8 个实例分锁更细，记录分布也不受各实例持有量偏差影响。单个热键仍落在同一片。

代价是单独清除一个实例的位置要扫 `O(NF)` 个切片。首轮在目录换版时用 `O(1)` 的指针切换让旧表整体失效，其他实例也要重新定位。若实例很多、前缀复用少，又无需跨实例求精确差集，按实例拆表更合适。不同池或不同布局（模型、块长、TP）始终分表。

## 3. 一条记录存什么

### 3.1 从 token 到物理键

按 `layout_id` 分表，表内只存 32 字节摘要。`layout_id` 是池、租户、模型及版本、块长 `B`、哈希配置、TP、`put_step` 和物理键模板等配置的 SHA-256。地址变化只更新实例目录。

1. `engines/vllm/keys.py` 的 `hash_token_block_chain` 从第 0 块生成摘要链，沿用引擎的 `sha256`、`PYTHONHASHSEED=0`、`extra_keys=None`。不足 `B` 个 token 的尾块留给引擎。
2. `KeyComputer.expand` 把一个摘要展开为 `F` 个物理键，按 `head_or_tp_rank` 编号。首轮 `put_step` 为 TP 的正整数因子，`F = TP / put_step`。反向解析事件时按部署模板重新编码，核对原键。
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
- **并发与回收。** 按摘要分片，每片一把锁。读时复制一个块的全部切片，写时只更新对应切片，网络查询放在锁外。空间紧时先收过期项，再用 CLOCK 跳过近期读过的块并清访问位。访问不延长位置有效期。后续可替换回收策略；新介质若也要判断本机位置，再为它单独配位图。
- **内存。** 一份表的记录占 `N × (56 + 40F)` 字节。`F=8` 时一块 376 B，100 万块约 359 MiB，双份约 717 MiB。进程 RSS 还要加哈希桶、分配器、队列和网络缓冲；若用 Python 对象逐项存字段，需另测对象开销。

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

## 5. 查询和差集预热

两个 KVCM 接口都用 HTTP POST、JSON。`/query` 接收从头开始的 token，`/query_by_hash` 接收同一顺序的完整摘要，每项 64 个十六进制字符。两者共用匹配逻辑。

```text
请求：{decision_id, layout_id, candidates: [{instance_id, generation}],
       token_ids: int[] 或 seq_hashes: hex[]}
响应：{decision_id, layout_id, master_epoch, directory_epoch, block_size, slice_count,
       pool_prefix_tokens, candidates: [{instance_id, generation, status,
       local_prefix_tokens, fillable_prefix_tokens, ranges: [{start, end,
       remote, unknown, missing, media_only, disk, local_disk, nof}]}]}
```

按请求顺序返回候选。`ranges` 用从 0 开始的块区间 `[start,end)`，相邻同值合并；各掩码是十六进制字符串，最低位代表**切片 0**，区别于表内的实例位图。候选代次不符时 `status=generation_mismatch`，该候选全为未知；正常为 `ok`。

一次顺序扫描，每块取一次记录。对 `C` 个候选逐片分类的成本是 `O(n × F × C)`：

1. `P` 是池内有可用 DRAM 的切片集合；对每个候选，`L` 是本机已有的切片，`A` 是本机确认缺失的切片。可补差集 `remote = A ∩ P`。目标未知时，即便池里有副本也先不复制。
2. 在 `A` 中，确认全池无 DRAM 的片按是否还有盘或 NoF 分为 `media_only` 和 `missing`。其余未归入本机或上述三类的片归 `unknown`。三个介质掩码独立返回。
3. 从头分别检查 `P`、`L`、`L ∪ remote` 是否包含全部 `F` 片，累计池内、本机、可补齐的连续 token 数。任一条件首次不满足，对应长度就停止增长，后面的块仍输出差集。

例如每块 128 个 token、两片，只有甲、乙两个实例，位置均已查清：

| 块号 | 片 0 在 | 片 1 在 | 甲要补 | 乙要补 |
|---|---|---|---|---|
| 0 | 甲 | 甲 | 无 | 两片 |
| 1 | 甲 | 乙 | 片 1 | 片 0 |
| 2 | 甲 | 甲 | 无 | 两片 |

池里能拼齐 384 个 token。甲连续命中 128，乙为 0。选甲只需补 `[1,2)` 的 `0x2`，用两段长度相减会把第 2 块也算进去。

Router 选定实例后直接下发请求。只取该目标 `fillable_prefix_tokens` 范围内的 `remote`，连同从头开始的原始 token 和目标代次异步提交 `SubmitIndexHint`。差集为空或缺少原始 token 时只选路。`PromoteFlow` 新增 DRAM-only 分支：重算完整计划，复核来源和目标，只复制提示中仍缺的片；若有新缺片或来源已失效，放弃本次提示。整段目标核验通过才发 READY。

## 6. 数据同步与高可用

- **发现和定位。** Master 开启 ZMQ 事件并保留 `object_key`。新键解析出摘要和切片，先记未知，排队做首次定位。`removed` 使对应切片失效；KVCM 的 READY 补发触发目标复查，引擎读 miss 只撤销受影响目标的判断，并重新检查来源。
- **纠偏。** 首次定位和热点抽查按物理键去重，限速调用只读 Admin `GET /batch_query_keys`，一次查齐各候选。它不续租、不触发 SSD 晋升。只有完整结果才能确认缺失；返回不全、查询失败或端点不明时保留未知。单副本驱逐可能没有事件，查询时按 TTL 剔除过期位置。
- **并发更新。** 发出查询时记下 `view_id、entry_id、切片号、revision`，返回时在锁内逐项比较。失效和更新都递增修订号，旧答复直接丢弃。Master 切主、目录换代或主事件流断档时更换视图，重新核对主身份、Admin/PUB 地址和段映射，从热键开始恢复。
- **切换。** 两个热副本独立订阅、各存全表，共享池的核验总预算由两者分摊。Router 在总计 3 ms 内查首选、必要时切一次备，只用与当前主和目录版本相符的一份结果。超时或两份都不可用时按健康和负载直通，跳过预热。选路新增同步 Master 查询为 0。TTL、表分片数和后台额度待压测确定。

## 7. 模块改动与验证重点

以下路径相对 `kvcm/kvcm/`。

| 模块 | 改动 |
|---|---|
| `engines/vllm/keys.py`、`instances.py` | 补物理键反解、布局校验、段反查和实例代次 |
| 新增 `index/table.py`、`index/matcher.py`、`api/index_http.py` | 分片表、位图匹配、两种查询入口 |
| `backends/mooncake/admin_main.py`、`api/events.py`、新增 `index/reconcile.py` | 逐键解析介质和错误，接事件、READY 和实际读 miss，合并定位与抽查 |
| `../proto/kvcm_intent.proto`、`task_engine.py`、`flows/promote.py` | 新增差集意图，按决策去重，和普通整段晋升分开 |
| `ledger.py`、`backends/mooncake/backend.py` | 现有 `rebuild()` 按完整计划核对任务数，会跳过只补一片的任务。新记录保存计划版本、预期提交序号和实际任务号，按子集恢复跟踪，按完整前缀验收。提交不全先查状态；旧记录沿用原规则 |

先拿部署镜像写出的真实键校验正反转换。用逐片集合实现核对两种查询，覆盖中间缺片、多源拼齐和未知目标。再模拟驱逐后旧回复到达、实例复用地址、差集提交中途重启和双副本断连，检查旧位置、重复复制和误报 READY。

8 实例下用同一批请求比较无索引、只选路、选路加预热。记录查询 P99、旁路率、未知率、RSS、Master 前台 P99，以及计入预热后的跨机字节和 TTFT，判断复制是否值得。

## 参考

- [KVCM：共享池索引调研](../../docs/research/kvcm-shared-pool-index-research.md)
- [KVCM：索引故障推演](../../docs/research/kvcm-index-resilience.md)
- [Mooncake v0.3.14：Conductor 表结构](https://github.com/kvcache-ai/Mooncake/blob/v0.3.14/mooncake-conductor/include/conductor/prefixindex/prefix_indexer.h)
- [Mooncake v0.3.14：Conductor 查询与淘汰](https://github.com/kvcache-ai/Mooncake/blob/v0.3.14/mooncake-conductor/src/prefixindex/prefix_indexer.cpp)
