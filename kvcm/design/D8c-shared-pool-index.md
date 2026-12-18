---
cursor:
  subagentId: "bc-9be89475-261d-5090-874c-e15bc240f48c"
---
# D8c: KVCM 共享池前缀与位置索引设计

**阶段：设计 · 首轮评审稿。** 本文细化 [D8 管理面](D8-joint-scheduling.md) 的共享池读视图，承接[第一轮索引调研](../../docs/research/kvcm-shared-pool-index-research.md)和[高可用推演](../../docs/research/kvcm-index-resilience.md)。Conductor 源码核查结论及对应提交见 §1.2。编码实现与第三阶段实测均未开始。建议初值、算例和验收门槛不是现网测量值或可用性承诺。

**核心决策：** 在 KVCM 侧部署两个独立、可丢弃的热读副本。每份以完整的链式块摘要查表，按物理切片记录 DRAM 位置；一次扫描给出每个候选的本机连续命中和可从别处补齐的缺片。Router 只从一份结果选路，至多对最终目标异步提交一次预热。新键先记“未知”，两份索引在同一池的后台总预算内分别查位置。索引全部失效时直接按健康和负载选路，**选路新增的同步 Master 调用始终为 0**。

## 1. 范围、假设与版本基线

### 1.1 边界和不可破坏的约束

**零修改 Mooncake 是 KVCM 的硬目标**：既不改 Mooncake Store 源码，也不维护定制版 Conductor。共享池前缀索引、位置判定与纠偏全部在 KVCM 侧实现；副本元数据仍以 Mooncake Master 为准。

| 主体 | 负责 | 不负责 |
|---|---|---|
| Mooncake Store / 引擎 | Master 维护物理键、副本和段元数据；引擎按原协议查位置、取得读保护、搬运、校验完整性并处理失败 | 不修改 Store 源码、对象键、写提交、租约、驱逐或读取协议；不要求 Master 理解逻辑前缀 |
| KVCM Index（下称索引） | 消费线索、核验位置、维护有时效的内存读视图；提供提示及可解释的未知状态 | 不持有 KV 数据，不接管 HBM/APC，不签发地址、pin、读取凭证或删除许可；不直接复制 |
| Router | 先按健康和负载筛候选，索引只加亲和信息；唯一决定这次请求去哪、是否值得发预热意图 | 不在请求线程查 Master、不因索引失效阻断请求、不要求等待 READY |
| KVCM 任务进程 | 复核目标与来源、限制预热资源、按缺片复制、落账、核验、补发 READY | 两个索引副本不各自执行任务；请求准入、限流、丢弃仍归 gateway |

首轮是一池、`default` 租户、单模型及 revision、同一固定 TP 布局、vLLM-Ascend 非逐层单组全注意力，最多 **8 个配置实例槽**。只索引从第 0 块开始的完整块。单一模板取 `group=0`、`cache_role=kv`、`cache_family=default`、PP/PCP/DCP 均为 1、DP=0；有效切片数由模板确定。无异构 TP、多模型、DeepInfer、混合注意力、额外 LoRA/多模态/请求 salt、跨租户或任意子串匹配。模板不符直接旁路。KVCM 的“本机”指指定切片落在指定 DRAM 段，既不是同一 IP 上任意一段，也不是 Lake 终局的 HBM 命中。

**“精确差集”的边界：** 对本次视图中仍有效、已核实的键逐片求差，不把未知当不存在，不用两个长度相减。它不是全池实时强一致快照。已知另有 DRAM 也不代表传输一定成功。数据面必须独立检查；不允许按索引告诉引擎跳过多少 prefill 或跳过任何实读验证。

### 1.2 固定事实与落地前提

| 基线 | 事实与取舍 |
|---|---|
| [lake `fb536532db39687ca244749ac69bb21e106d2678`](https://github.com/5x8-40/lake/tree/fb536532db39687ca244749ac69bb21e106d2678/kvcm) | 按 [D8 的派生视图与请求环预算][d8]、[过载边界][slo]；本方案将 D8 中尚未确定的单视图部署收敛为双热，但不引入其他层的管理职责。当前 `KvcmIntent` 只有整前缀意图和任务查询，没有本设计的查询服务。 |
| [Mooncake `v0.3.13.post1`，`719735896c86b56fabec6cf3e825fb2ea640597a`][tree] | 本轮部署基线。只有 Conductor 文档，没有其服务实现。有可选 Master ZMQ PUB 和 [Admin 批量精确键查询][batch]。照用这两个入口，不依赖上游 `/query` 服务、带水位快照、事件回放或逐副本变更流。 |
| [Conductor `1fc27b62` 的 `PrefixCacheTable::Query`][query] | 借用有序链式前缀、按整块扫描、首洞截断。其 CPU 判断仅为 `!cpu_owners.empty()`，不分目标段和 TP 完整性；[写序淘汰][evict]不保护只读热点。**不引入这个库**，也不把本机 DRAM 伪装成 GPU。借用[llm-d 的订阅/解码/缺口处理分层][llmd]，无回放时走失效和重验。 |
| 对照：[Mooncake `v0.3.14`（`e1ea5d31bb5e`）][release] 与 [本次核查的 `main` 快照（`d12b24a770cf`）][main] | `v0.3.14` 已提供可运行的 [C++20 `mooncake_conductor` 服务][exe]，含 [MessagePack HTTP `/register`、`/query` 等接口][http]和 [vLLM-Ascend 复合键解析][parser]，具体键模板仍需对拍。但两版 Store ZMQ 事件都不带副本物理落点；[发布版驱逐处理][remove14]和 [main 介质变更处理][remove-main]反映介质变化，同介质仍有其他副本时不能据此定位被驱逐的单份副本。`kCpuShare` 在[发布版][cpu14]与 [main][cpu-main] 都按共享持有者集合非空判命中；引擎的 `cpu_local` 不等于共享池在目标实例 DRAM 的落点。两者均不提供本方案要求的通用 TP 全片校验与逐目标缺片差集，**即使升级到 v0.3.14，仍需要 KVCM 独立位置索引**。 |
| 引擎与哈希 | 基准对拍 [Ascend `v0.26.0rc1` 的 PoolKey][rc]、[lake gitlink `63800d26`][asc] 与 [vLLM `027b6f3a`][vhash]。rc1 有 `@pcp:0@dcp:0`，后者只有 `@dcp:0`。**部署清单只能选择一个**，记录实际镜像 digest、键版本和 golden vectors，不自动混用。 |

上线清单须提供：池标识、当前可验证的 Master 主视图及 RPC→Admin/PUB 地址映射、实例进程代次和有序段、事件源身份、哈希与布局清单、预算、读 miss 上报路径。不是所有输入今天都存在，尤其不能把现有 `InstanceWatcher` 占位或引擎 `BlockStored` 当作实际读失败反馈。

## 2. 总体架构与交互时序

### 2.1 部署与信任边界

```mermaid
flowchart LR
  R["Router：健康/负载 + 可选亲和"]
  E["执行实例 0..7：vLLM-Ascend"]
  T["KVCM 任务进程：唯一预热执行入口"]
  M["Mooncake Master：副本权威"]
  P["共享池 DRAM / 盘 / NoF"]
  D["部署清单：主视图、段、实例代次"]
  subgraph A["故障域 A"]
    IA["Index A：订阅、内存表、两队列、半份预算"]
  end
  subgraph B["故障域 B"]
    IB["Index B：订阅、内存表、两队列、半份预算"]
  end
  R -->|只读首选| IA
  R -.->|限时切备| IB
  R -->|直接放行| E
  R -.->|只对选中目标提交意图| T
  M -->|ZMQ 原键| IA & IB
  T -->|READY| IA & IB
  E -->|读 miss| IA & IB
  D --> IA & IB
  IA & IB -.->|后台限速 Admin| M
  T -->|已有任务与核验链| M
  E -->|正常查读| M
  E -->|实际读取| P
```

索引 A/B 各一进程、各自订阅、独立内存与健康状态，无共享缓存、读法定人数或跨副本写同步。部署在不同宿主/故障域，与预热执行器分进程、线程池和资源配额。两个副本都接收所有 Master/READY/miss 输入；对仅靠请求发现的热点，Router 另将按摘要采样的热键批次非阻塞送两份（不含 token，不等回执，不调用位置查询）。热键通道关闭不影响请求，不能靠线上只读 A 把 B 永久留冷。首次发布用现有 KVCM Python 模块与镜像已提供的引擎能力，不在本设计中选定新运行时、框架或新依赖。

### 2.2 链路一：在线查询和预热

1. Router 先算无索引的健康/负载基础结果，登记本次决策号、候选实例代次和单调时钟截止点。没有健康实例按既有故障路径处理，不由索引恢复资格。
2. 已有经对拍的完整摘要链时请求 `/query_by_hash`；否则已有 token 才走 `/query`。不为索引额外同步请求 tokenizer 或 Master。索引在内存中一次扫描，返回所有候选；无位置的热键只做有界异步入队。
3. 对健康且负载可比的候选，优先较长的 `local_prefix_tokens`，再按较少的可补片数和原负载排序；现有排队/容量硬约束优先。建议先只在基础策略的同一负载档内打破平局；未知不加分、不按零复制成本奖励、不把公共的池前缀重复当作本机收益。过期、错误或超时按 §6 切备/旁路。
4. 唯一选中目标后立即下发推理。若存在可连续补齐的缺片、剩余预热窗口和后台预算，向 KVCM 任务进程异步发送**至多一个**意图；放行与意图发送不相互等待。预热可能只惠及后续请求，不承诺本次已建立的读会话改选副本。
5. 引擎照常从 Store 读取；定向 miss 反馈给两份索引。任务核验成功再补发 READY。响应迟到不得触发第二次选路或预热。

### 2.3 链路二：写入事件与首次定位

`PutEnd → Master PUB → A、B 分别解码原键 → 逻辑摘要 + 切片序号 → 新切片 UNKNOWN → 首次定位队列 → 每份按额度聚批 GET → 逐键校验代次/修订 → 原子发布该逻辑块新观测`。同一块分多次到达，未齐不报完整；未排进队列、不足预算或缺少端点映射时仍为未知。`stored(cpu)` 只说明曾有内存对象，**首次 Admin 查询承担定位，不只是抽查**。READY 补发是额外的目标线索，不能替代对冲突和迟到的防护。

### 2.4 链路三：后台纠偏和切换

读热度、临近过期、READY、miss 和断流恢复触发抽查；和首次定位共享总桶。即使抽查排队，查询也实时检查 TTL。A 卡住时 Router 仍在本次预算内切 B，B 用自己的观测回答，不等 A 同步。两者不可用时基础结果直接生效，既不发预热也不把请求转成同步查池。恢复副本先接流和定向核验，再影子比较、逐步接查询；详见 §6。

## 3. 核心数据模型、并发与内存

### 3.1 身份与键的双向映射

- `layout_id = SHA256(规范化部署清单)`，小写 64 位十六进制。清单用 UTF-8、字段名排序、无多余空白的 JSON，不含浮点数；覆盖池/租户、模型名及 revision、镜像与 PoolKey 模板版本、哈希算法与 seed、块长 B、TP、`put_step`、各并行维、group/role/family、物理键顺序。不含运行中变动的地址。固定 `PYTHONHASHSEED=0`、`sha256`、`extra_keys=None`，哈希粒度等于池块长，复用 [`hash_token_block_chain`][keys]，禁止用自行拼接字节的简化哈希。
- `H[j] = vLLM.hash_block_tokens(hash_fn, H[j-1], tokens[jB:(j+1)B], None)`，从第 0 块、首父 `None` 开始。`n=floor(len(tokens)/B)`，只取满块。内部主键为本布局下 `H[j]` 的 32 字节全摘要；哈希表桶冲突须比较完整值。低 64 位事件值不能反推全键。
- `K(j,r)=KeyComputer.expand([H[j].hex()])[r]`，`r` 是 `head_or_tp_rank` 的规范序号，按解析的 rank 排序而非字符串字典序。当前模板 `F=max(TP // max(put_step,1),1)`；启动要求 `put_step>0` 且整除，真实写出的键集、`build_plan` 与 `F` 一致，否则停用该布局。`F` 不等于候选数。反解从固定后缀解析，校验命名空间、所有标签、值域和摘要长度，重新编码必须逐字节等于收到的键；逗号不可进入本版 Admin 键。在线表不存每份长字符串。
- 每个槽 `i∈[0,7]` 记录 `instance_id, instance_generation, target[r], segment_id[r], client_id[r], 状态`。由部署登记的 rank 顺序和 `/get_segments_detail` 交叉校验，同时要求 `segment_name==te_endpoint`、段身份唯一且活跃。构造只读反向表 `transport_endpoint → (slot,r,segment_id,client_id)`。无归属、重复、同机错段均不得猜成本机；池中额外的来源段必须明确登记为可用来源，否则仅作未核实线索。实例槽位不可在同目录代内复用。

### 3.2 按逻辑块存切片状态

每份索引只有一个生效的布局。全局只读根含 `layout_id、master_epoch、directory_epoch、stream_epoch、boot_id` 与段映射；`boot_id` 是随机启动标识。块头含完整摘要、唯一 `entry_id`、根代号、局部发布版本、热度标记和回收链槽。每块有 `F` 个定长切片记录：

| 字段 | 写入和解释 |
|---|---|
| `known8, present8` | 每 bit 对应一目标实例。`present8 ⊆ known8`。`known=0` 为 UNKNOWN；`known=1,present=0` 为经完整返回确认目标段 ABSENT；二者均 1 为 PRESENT。根/目录不符、过期或定向失效先清对应可信位。 |
| `dram_state, media, source_flags` | 物理键在池的 DRAM 三态，独立于目标槽。`media` 分别记 `disk`、`local_disk`、`nof`；`source_flags` 标识可信来源、未核实端点、READY 待重验等。一个键可同时有 DRAM 与盘。只有可信来源才算可供片；仅有无法映射的 DRAM 端点时非“无 DRAM”，而是 UNKNOWN。 |
| `revision, observed_at, expires_at, flags` | 切片本地 64 位修订，单调时钟观测/到期，负证据和失效原因。失效后仍可保留摘要作排查，不再返回原位置。证据按切片整行替换，局部失效只减可信度，不给其他位续期。 |

同一份 Admin 返回提供该物理键的完整位置集合，所有已通过目录校验的目标据此同时设正、负位；有可信 DRAM 但不在任一候选段，仍可记 `dram_state=PRESENT`。仅当目标段明确不在完整集合且池内有合格的另一端点时，才允许报“可补片”。目标已在则不报差集；其他端点有无副本与此无关。若某个端点失效无法证明还存在其他来源，先把池 DRAM 状态降未知。**不从 `present8==0` 推断池里没副本**。首轮目录或主视图更换采取整代失效，不逐块扫描改位；代价是未变实例也需重验，但消除同地址复用歧义。

### 3.3 并发读写、过期和淘汰

1. 以摘要前若干位分到 64 个固定分片（压测 16/64/256）；同一逻辑块所有切片同片。每片独立短互斥锁、紧凑槽池和摘要→槽映射。更新由分片归属的写队列串行处理；同批同块合并后一次发布。持锁只做代次比较、定长拷贝和指针/槽替换，不做哈希链计算、HTTP、解码、日志或全表清理。跨片不同时持锁；回调只投递结果，不直接改表。
2. 读者固定一份根，按请求顺序取每块一致的切片副本，释放锁后计算；遇锁等待超出剩余预算该块记未知，不能跳洞。返回前复核根、有效期和本次最早到期时间；根已换或证据已过期则舍弃本次结果。跨块是弱一致观测，不声称得到物理快照。读热度通过有界采样队列合并，不在查询锁内移动链表。分片不能消除 Python GIL；哈希、编解码、锁等待、事件吞吐分别在实测中验收，不按线程数推算并行度。
3. 使用分片两段式 CLOCK：新项进试用区，首次访问置引用位，跨轮再命中升保护区；保护区上限建议 70%，其余留给新写，周期清引用位、冷却降级。热度仅决定保留和抽查优先级，**绝不能延长证据 TTL**。读时即时判过期，后台时间轮每次限量处理；先淘汰过期待清项/冷负项，再扫试用区、降级无引用保护项。每次写扫描有上限，无可用槽则拒收冷线索并计数，不能在锁内清掉 10% 全表。释放索引槽绝不删除池数据。
4. `entry_id` 在进程内单调不复用；到达上限换 `boot_id` 并清代。淘汰不等待网络；晚回复只能更新原槽身份，不能重建已删除条目。原始事件没有足够因果信息，不能凭迟到事件直接复活正位。高水位建议占 RSS 限额 80% 停冷键、回收到 70%，90% 停所有新分配并告警；阈值须计入时间轮、网络缓冲和在途回复。队列同时限条数和字节。

### 3.4 RSS 如何估算

设 `N` 是单份保留的不同逻辑摘要数（含部分块、负项与待定位项），`F` 为物理切片数，`R` 为平均 DRAM 副本数。全齐时约 `NF` 把键、`NFR` 份数据；若池可用容量为 `C`、每块所有切片实占合计 `S`，满池逻辑量级约 `C/(S×R)`，另计不完整、盘上和已淘汰但仍在视图的项。以高峰 distinct 与最紧张段实测修正。固定 8 位压缩后并不为每副本复制完整键，`R` 主要影响 Admin 响应、数据容量和解码成本。

`RSS_one ≈ RSS_base + Q_bytes + HTTP_buffers + readers + α × N × (header + F × slice)`；`RSS_pair ≈ 2 × RSS_one`，滚动更新另计额外进程。`α` 含哈希槽空余、对齐及碎片；要测换代和字典扩容峰值，不在内存中复制整表。例：**假设**固定项合计 256 MiB，紧凑头及索引开销 96 B，切片 32 B，`α=1.5`。这是容量规划输入，不是 Python 对象大小；实现用紧凑数组，显式测量引擎 import、摘要字典、分配器和容器 RSS。若使用逐键 Python 对象树，不得引用下表作为上界。

| N | F=2 单份 / 双份 MiB | F=8 单份 / 双份 MiB |
|---:|---:|---:|
| 10 万 | 278.9 / 557.8 | 306.4 / 612.7 |
| 100 万 | 484.9 / 969.8 | 759.5 / 1,519.1 |
| 500 万 | 1,400.4 / 2,800.8 | 2,773.7 / 5,547.4 |

从目标进程 RSS 上限 `M` 倒推 `N_cap=floor((0.8M−实测固定项−峰值临时项)/(α×(header+F×slice)))`，按分片分配，非正则不能启用。双副本各需独立容纳热集；不能把一份热集平分给 A/B。

## 4. 查询 API 与双层匹配算法

### 4.1 请求契约

以下是**KVCM 新接口**，借用 Conductor 风格，不是对 post1 的调用。内部 `POST /query` 或 `POST /query_by_hash`，UTF-8 JSON，版本 `v1`，部署侧限制调用者、请求体大小及超时；不记录明文 token、原键、摘要或地址。首轮建议请求体和响应各 ≤2 MiB、满块数 ≤1,024；按实际布局在启动时检查最坏响应能否容纳。8 个候选、F=8、1,024 块完全无法合并时，光 8,192 个紧凑 JSON 区间按四位序号估算就约 1.12 MiB；**协议容量不是热路径时延保证**，应另按实测确定在线窗口。超限统一报错，不静默截尾；超过主路径预算直接旁路。以下字段均必填（两种输入二选一），不接受 null、重复键及未知字段。

| 请求字段 | 类型与约束 |
|---|---|
| `version, request_id, decision_id` | `"v1"`；客户端幂等关联字符串、当前路由决策字符串，各 1–64 ASCII 字符，切备重试沿用，重新决策换号 |
| `pool_id, tenant_id, model, layout_id, block_size` | 非空字符串、`"default"`、模型名、64 位小写 hex、正整数 B；必须精确命中本部署 |
| `candidates` | 长度 1–8 的有序数组，每项 `{instance_id:string, generation:string}`，非空、唯一，必须属于部署清单；代次不符单独标记，不删行 |
| `timeout_us` | 正整数，调用方剩余微秒预算，服务取本地上限与其较小值，Router 另持本地硬截止点 |
| `token_ids`，仅 `/query` | 非负 int32 数组，长度在部署模型输入上限内；从 prompt 起点传入，保留满块，空输入合法 |
| `seq_hashes`，仅 `/query_by_hash` | 从首块起连续的完整滚动摘要数组，每项 64 位小写 hex，不接受独立块 hash、整数或低 64 位；空数组合法。调用方承担链序及布局一致性，服务无法从摘要反推父子关系 |

两路互斥，不收自定义起始偏移、隐式 `block_hash` 别名或额外 salt。`/query_by_hash` 输入长度等于满块数，不声称知道尾部 token。调用方如需预热须另持原始前缀 token 并使用同一哈希配置，否则只选路。

### 4.2 成功响应与错误

```text
Result = {
  version:"v1", request_id:string, decision_id:string, layout_id:hex64,
  replica_id:"A"|"B", boot_id:string, master_epoch:string, directory_epoch:string,
  quality:"active"|"partial", block_size:uint, slice_count:uint,
  full_blocks:uint, ignored_tail_tokens:uint, pool_prefix_tokens:uint,
  min_valid_for_ms:uint, candidates:Candidate[]
}
Candidate = {
  instance_id:string, generation:string, status:"ok"|"generation_mismatch"|"unavailable",
  local_prefix_tokens:uint, fillable_prefix_tokens:uint,
  first_local_break:"end"|"remote"|"media_only"|"missing"|"unknown"|"mixed",
  ranges:Run[]
}
Run = {start:uint, end:uint, remote:mask, unknown:mask, missing:mask,
       media_only:mask, disk:mask, local_disk:mask, nof:mask}
```

- `uint` 是非负整数，长度用 token，区间 `[start,end)` 用从 0 开始的块序号。`mask` 为 `0x` 加固定 `ceil(F/4)` 位小写 hex，最低位代表切片 0；高位清零。`ranges` 按序、无重叠、覆盖所有满块，所有掩码相同的相邻块合并，空输入 `[]`。不返回段名、物理地址、裸键或许可。候选数组与请求同序同长，`generation` 回显请求值，仅 `status=ok` 表示与当前登记匹配。`directory_epoch` 为部署分发的统一目录版本（或规范化登记和段代次的摘要），不是副本本地计数器；Router、任务进程与双副本使用同一身份定义。
- `remote` 为已证实目标缺失、另一处存在合格 DRAM 的**精确切片差集**；`unknown` 包含目标或来源未明；`missing` 是目标无且池中确认无可用副本、无盘/NoF 线索；`media_only` 意味已确认无 DRAM、但有盘或 NoF。这四者互斥，`local = ALL & ~(remote|unknown|missing|media_only)`。后三个介质位图为同时观测到的介质事实，可重叠，也可与 DRAM 共存；没有有效证据时不填正位。单候选不可用时整行 unknown，长度为 0，不能按其差集预热。
- `local_prefix_tokens` 从头仅接受全 local；`fillable_prefix_tokens` 从头接受每片 local 或 remote，可包含多个不同来源；`pool_prefix_tokens` 只要求每片在池中均有合格 DRAM，不依赖目标映射。前两者不越过各自首洞，`local ≤ fillable ≤ pool ≤ nB`；`first_local_break` 取首个非全本地块的非零缺类，多类为 `mixed`。`ranges` 仍列出洞后信息，不把孤块累计进长度。
- `quality=partial` 表示存在未知、候选不可用或来源不完整；只消费仍有效的正证据。`min_valid_for_ms` 取使用过的证据和根健康资格的最短剩余寿命向下取整，无有效证据为 0。Router 扣除本次往返耗时，非正则不使用；它是提示新鲜度，不是读租约。摘要查询 `ignored_tail_tokens=0`，token 查询为实际尾长。
- 失败统一 `{version:"v1",request_id:string,decision_id:string,error:{code:string,retryable:bool}}`，无法解析标识时回空串。400 `INVALID_ARGUMENT`、409 `LAYOUT_MISMATCH`、413 `SIZE_LIMIT` 不重试；503 `NOT_READY/BUSY`、504 `DEADLINE` 可在总预算内切一次备；网络失败同理。普通 miss、未知、空前缀为 200，不因另一份结果也许更长而重试。协议/回显/掩码校验失败不使用结果，告警并按故障处理。

### 4.3 逐块单遍匹配

```text
ALL = (1 << F) - 1
local_open[i] = fill_open[i] = candidate_valid[i]; pool_open = true
所有长度 = 0；各候选 ranges = []
for j, H in enumerate(完整摘要链):
    snap = 读取 H 的一致切片观测，按当前根、TTL、端点资格过滤；未见视作未知
    P = 所有 dram_state 为 PRESENT 的切片位图
    若 P != ALL 则 pool_open = false
    若 pool_open 则 pool_prefix_tokens += B
    for i in candidates:
        L = 该实例已确认在预期端点的切片位图
        A = 该实例已确认缺少的切片位图；不可用候选 L=A=0
        remote = A & P
        no_mem = A & 已确认全池无 DRAM 的切片位图
        media_only = no_mem & (disk | local_disk | nof)
        missing = no_mem & ~media_only
        unknown = ALL & ~(L | remote | media_only | missing)
        若 L != ALL 则关闭 local_open[i] 并仅首次记录断点类型
        若 (L | remote) != ALL 则关闭 fill_open[i]
        对仍打开的两个游标分别累加 B
        追加或合并该块的 Run（包含同时存在的各介质位图）
返回前检查根和最短有效期；不符合则丢弃
```

`L` 必为 `P` 子集。查询只生成一次链、每块一次索引访问，时间为哈希输入加 `O(n×F×候选数)`，候选最多 8；用 8 位目标掩码可一次合并多实例。临时内存按一块切片和输出区间数计；不能为查本机最长前缀在首次缺口直接结束整个差集扫描。

**验算例**：B=128、F=2，A 与 B 两实例，均为已确认状态；第 0 块全在 A，第 1 块切片 0 在 A、1 在 B，第 2 块又全在 A；第 3 块两片只有盘，第 4 块未定位。区间均为单块，以下省略未置位的掩码。

| 块 | A | B |
|---|---|---|
| 0 | 全本地 | `remote=0x3` |
| 1 | `remote=0x2` | `remote=0x1` |
| 2 | 全本地 | `remote=0x3` |
| 3 | `media_only=disk=0x3` | 同左 |
| 4 | `unknown=0x3` | 同左 |

池连续 384，A 本机 128，B 本机 0，二者都能补齐至 384。若选 A，只补块 1 的切片 1；不能复制整个 `[128,384)`，也不能把块 1 单独当成从头开始的 token 链。第 3 块切断预热前缀，第 4 块不猜位置。

另一个边界例：若第 1 块切片 0 在 A、切片 1 仅有 `stored` 但尚未定位，则 A 在该块 `unknown=0x2,remote=0x0`，B 为 `unknown=0x2,remote=0x1`。两者和池的可补连续边界都停在 128；B 虽知道一个可补片，也不得据此复制不完整的第 1 块。

### 4.4 只对选定目标触发预热

当前 [`SubmitIntent`][intent] 只传 `Prefix(model_id,token_ids)` 与目标；[普通 PromoteFlow][promote] 在缺内存时会触发提回，随后可整前缀提交。**不能把索引提示直接透传给这个默认路径**，否则可能把未知、仅盘或本来已在的切片变成额外任务。

1. 仅当 `status=ok`、仍在有效窗口、`fillable>local` 且 `[0,fillable/B)` 中有非空 `remote` 时考虑预热。保留原前缀 `tokens[:fillable]`，收集该范围的精确 `remote`，按在途字节、每段空间及预计可用窗口裁到整块边界，裁后为空则不发。不允许用不连续片段重新算链。没有足够窗口或只持摘要时不发；不按候选扇出。
2. 新增**独立的** `SubmitIndexHint` 方法，复用任务回执与 `GetTask`，不让旧服务忽略附加字段后退回整条复制。请求为 `{prefix,target,generation,layout_id,master_epoch,directory_epoch,decision_id,ttl_ms,missing_ranges:[{start,end,mask}]}`，只带非空、已裁剪的区间。旧服务 `UNIMPLEMENTED` 时跳过；不重试旧 RPC。入口验布局、代次、剩余时限、掩码、序号和目标。`ttl_ms` 表示剩余意图时限，接收后以本地单调时钟扣排队时间，发送端同时设 RPC deadline；不能替代事实重验。
3. 任务进程新增 `PromoteFlow` 的 **DRAM-only 提示分支**：不走普通 `exists → check_promote → promote` 链。以当前目录重算全量 `verify_plan`，使用任务专属预算批查；只有仍有可用 DRAM 且目标确缺、且在提示内的键进入 `submit_plan`。目标已到则跳过；有新缺片不在提示、仅盘、查询不全、来源不可用或过期则停止该提示，不扩大复制。全已在走整体验证后 READY，不发空任务。原有显式意图不改语义。
4. 一个任务进程作为唯一入口，按 `decision_id` 有界去重、按 `(布局,目标代次,整前缀)` 合并在途意图、按物理键合并复制：同键同目标等现有任务后重验，不同目标串行重查，避免 Store 的同键复制冲突。分段累计新占用并扣本地在途预留；按键数、字节、并发闸限制，绝不默认全量展开并发。Master 自选源，不承诺使用指定来源。冲突、部分提交、超时只记账和观察；放弃跟踪不等于取消底层任务。
5. 落账区分 `verify_plan` 与 `submit_plan`（§7）；成功必须对**整个裁剪后的前缀**逐片复核目标 DRAM 和代次，再进入 `_on_ready`。仅任务成功、局部成功或先前出现过副本均不够。补发失败不回滚已核验的任务；索引靠后续核验修复。索引触发的保活单独限量，不能因每次查询续租。

## 5. 事件接入、首次定位和一致性纠偏

### 5.1 输入与状态转换

**Master。** 要求构建 `ENABLE_KV_EVENTS=ON`、运行 `--enable_kv_events`、配置独立的 `--kv_events_bind_endpoint`、`--kv_events_backend_id`、保留 `--kv_events_emit_object_key=true`；检查 `/kv_events/status` 和一条已知复合键样本。编译关闭是空实现，不是调运行参数能补开的；换为同版本带开关的构建不改源码。事件关闭、原键关或样本不符只允许受限试运行，不通过完整上线门槛。

订阅 `[空 topic, 8 字节大端 seq, MsgPack [timestamp_ms, events, batch_dp]]`，按来源限制帧长、事件数、嵌套深度和队列字节。按 [post1 的实际编码][pub]接受事件级 `dp_rank=nil`、`seq_hashes=[]`，取 `event_type, event_id, tenant_id, backend_id, medium, object_key`；`group_id` 不是 TP 序号，`backend_id` 不是副本段。`skipped_unparsed_keys` 也统计仍发出复合键的情况，单独看原键解码成功率。仅接受登记来源与固定模板；同流重复批次无操作，未知帧拒收并记录损失。

| 线索 | 立即处理 | 确认路径 |
|---|---|---|
| `stored` | 新键建 UNKNOWN，已有键的冲突观测失效并加修订；记录介质线索，不发布位置 | 首次队列，真正落在何处由 Admin 判定 |
| `removed` | 仅该物理键对应切片转 UNKNOWN，清可用位、加修订；不能清整条前缀、整实例或无条件认定全池永久删除 | 热键优先重验；确认不存在才短期负缓存 |
| KVCM READY | 现有按目标端点补发的 `BlockStored`，校验来源、DP=0、group=0、`CPU/cpu`、满块链、实例代次。写入 `ready_pending` 目标线索并优先核验；不抹掉其他位置 | 现有帧无可比较的 Master 修订号；收到后**不直接覆盖正负事实**。重新核验后才置位。若仅有低 64 位，用可信完整 token 链重算并比对；不能重算则不猜 |
| 引擎实际读 miss | 仅撤销相应目标、切片、代次的可信位，增加修订，连带失效依赖该位的来源判断；保留其余独立已证实的位置 | 高优先级重验。远端读成功不反证本机不存在，超时/短读不等于全池删除 |
| TTL 到、槽回收、流不完整 | 读时立即不再使用相关旧值；热度可留 | 后台重验；没有预算保持未知，无同步回查 |

**READY 和 miss 接入细节。** 两份副本各订阅同一组独立 READY 端点，按部署清单绑定目标和发布进程代次，不与引擎原生 PUB 混流。READY 与当前负证据冲突时先降未知再核验，并合并重复提示。普通引擎 `BlockStored` 即使可收，也不代表最终落段。当前 [EventPublisher][ready] 队列满可在分配序号前丢消息；不能假设无 gap 即无遗漏。

新增内部 `POST /feedback/miss`，引擎读结果适配器异步投递给 A、B，单批最多 128 条：`{version:"v1",source_id,source_generation,seq,items:[{decision_id,layout_id,instance_id,generation,block_hash:hex64,slice_mask:mask,reason}]}`。`reason=target_absent|not_ready|read_timeout|short_read|transfer_error`；能定位到切片才改该片，只有请求级失败则只给健康指标和抽查线索。按登记来源与代次校验，按流序号和项去重；旧代丢弃，当前代不可排序的旧 miss 最多使局部未知，绝不写入负事实。返回 202 仅表示接收线索，队列满返回 503 且发送方有界丢弃计数，不阻塞引擎。现有引擎若不能导出实际读结果，需要在引擎适配边界新增观测接线；不能用 `exists=false`、APC miss 或日志推测替代。

### 5.2 两个队列、一个池总预算

- **首次定位 Q₁**：普通新写、未见过的请求热键。**热点抽查 Q₂**：miss/READY 冲突、临期热键、断流恢复和少量随机对照。每份按 `(根代,摘要,r)` 去重，同键同份最多一次在途；合并优先级、保留最新修订，已在途则标 `dirty`，完成后至多再排一次。过长等待不发过时作业；满时先丢冷线索、保留失效状态，丢弃本身不制造负证据。每队列建议起测上限 32,768 键或 16 MiB，先到为准，按实测校正。
- **总预算先减后分**：从 Master 可承受余量先扣前台、现有续租/任务核验、控制探针和安全余量，余下逐维记 `G=(keys/s, GET/s, bytes/s, actual_inflight)`。另给新增预热任务（含任务前后核验、复制、保活）明确配额，不能挤进索引桶或无限扩张。两副本固定各 `G/2`，并发整数向下取整，余数保留；单份故障不自动借另一半。两份都要覆盖相同热集，**同一键可能实际查两遍**。不靠相互转发真值省略独立核验。
- 单份 Q₁/Q₂ 建议按物理键成本 60:40 加权轮转，空闲份额可在本副本内借用；Q₂ 内 miss/READY 优先但保留临期热键份额。令牌按单调时钟补充，桶深建议 0.25 秒额度且能容纳一个合规小批；不足一批则缩批或等待，启动空桶、加抖动。每批同时取得键、GET、双向应用字节和真实并发额度，任何一维不足都不能发。重试重新付费。请求前按实际编码长度和配置的响应上界预留，返回按实结算；流式限读，超上界丢弃并计超额债务、缩批，网络硬上限另由部署限速保障。超时取消协程**不能**提前归还仍在阻塞的线程名额。
- 每批先按物理键去重，按现有 [MainlineAdmin 编码长度][admin]逐键百分号编码，逗号分隔，要求 `36 + Σ编码键字节 + (n−1) ≤ 8192`，同时遵守代理更低限制、响应上限和批等待窗口（建议 2 ms）。单键超限隔离告警，不能照旧单发。令牌按**实际拆出的每个 GET**扣费；不能只给一次 Python 外层调用计费。Admin 数据路径只允许 `GET /batch_query_keys`，不用会续租或累计命中的 `exists`、`GetReplicaList` 或 `/query_key` 做轮询。
- 一次查回同键所有位置，映射全部候选，禁止按 8 个目标发 8 份查询。`success=true` 仍逐键解析 `ok/error`；`values[].transport_endpoint_` 经目录验证后算 DRAM；`disk_values/local_disk_values/nof_values` 单列。明确 `OBJECT_NOT_FOUND` 且代次有效才能负缓存，`REPLICA_IS_NOT_READY`、短回、未知端点、解析错误、非 2xx、超时不可冒充不存在。临时整批失败不延长旧证据；冲突项保持未知。有效行独立提交，坏行退避。异常率升高暂停冷查，指数退避加抖动，仅留控制探针。

**预算是否足够要算两遍。** 每副本去重后的首次定位需求 `W`，待持续覆盖热片数 `H`，目标刷新周期 `T_refresh`，冲突等额外开销 `D`；要维持同一热集，双副本至少约 `2×(W + H/T_refresh + D)` 键/秒，扣除实际合并重叠。抽样 `p` 比例的 `NF` 键每 `T` 秒另计 `2pNF/T`，不能用抽样量替代首次定位量。例：每份 `W=1,000/s、H=20,000、T_refresh=5s、D=0`，约需全池 10,000 键/秒。每个编码键 183 B 时一批最多 44 键，至少约 228 GET/s，未含重试、短批和响应；只是一组假设。若预算只有一半，优先缩热集和牺牲覆盖，不私自延长 TTL 或突破预算。实测同时看两份实际字节、Master 锁等待和前台 P99。

### 5.3 防旧回复与静默失效

1. 每次查询物理键时捕获 `ticket=(boot_id,master_epoch,directory_epoch,stream_epoch,entry_id,r,revision,attempt_id,sent_mono)`。根在发起时与落表时都必须健康；所有可能使旧答复失真的事件、目录切代、miss、超时放弃都会使相应票据失效。只允许同一有效尝试、同身份、同修订且未过期的回复替换切片，并递增修订。旧回复只计数，绝不 `upsert` 重建缺失条目。
2. 例：发起查询时修订 7，收到撤销变 8、旧正回复晚到被丢弃；又收到 READY 仅触发新核验，只有新票据才可写回。即使此时槽被回收又分配，`entry_id` 也不同。跨事件源不能比较 `seq` 或墙钟，收到无法排序的矛盾只降低把握，不用“最新时间戳获胜”。
3. 正 TTL 建议起测 10 秒、负 TTL 1 秒，热项在正 TTL 的 40%–60% 加抖动排查；起算点取核验请求发出时的本地单调时钟，过期回复直接弃。心跳、读热度、重复事件都不续期。单副本驱逐未发事件时，下一次有效抽查、定向 miss 或过期中最早者使旧条目失效；若 Master 自身仍报陈旧位置，TTL 不能保证物理真值。有持续 miss 的目标/片进入短期隔离，至少一次重新核验且端点健康恢复后再加分，重复冲突告警。
4. Master 的批次序号只在当前订阅代内比较，起始可不是 1；缺口、倒退疑似重启、重连、订阅队列溢出或无法界定范围的解码失败，切换 `stream_epoch` 并隔离旧回调。Master 缺口使该池旧观测退为待查键；READY/miss 仅是辅助流，断档不清其他独立 Admin 观测，标部分可信并加速受影响热项重验。无回放时不伪造连续水位。没有任何事件能保证捕获每次 CopyEnd、MoveEnd 或单副本驱逐。

## 6. 高可用、直通降级与恢复

### 6.1 Router 在毫秒预算内切备

以 D8 请求环 **完整决策 <5 ms** 为目标。建议首轮从已有 token/摘要、候选和基础负载可用起计：前处理及基础决策 1 ms，索引总窗口 3 ms（含编码、网络、排队和解码），最终打分/下发预留 1 ms；每次按实际剩余时间收紧。不能把 5 ms 给每个副本各用一次。过长输入无法赶上就旁路，并统计超预算旁路率。

| 状态 | 行为 |
|---|---|
| 常态 | Router 保持两个独立连接和后台健康结果，稳定选择一份首选，另一份热备。正常每请求只查一次；后台低比例影子比较不参与选路。 |
| 首选超时/断连 | 建议 1.5 ms 首选子截止点；仍有总窗口且备份可用才切一次，剩余不足直接旁路。按请求尝试号接受唯一未过期回包，迟到回包不合并、不二次发送意图。连续 3 次故障建议熔断 1 秒，半开只给探针，恢复后逐步放量。 |
| 部分或陈旧 | 只采信本次同目录、同布局、同主视图且仍有效的证据；未知不给加分。无有效证据按基础结果走。禁止把 A/B 的前缀取最大值或拼接两份切片。 |
| 两份不可用 / 总开关关闭 | 直接用先前得到的健康与负载结果，不依赖索引健康检查、不等恢复、**不发预热、不同步查 Master、不把未知报作物理 miss**。引擎原有查询与存储读取照常，独立计量。 |

查询服务暴露 `/live`（进程循环活着）、`/ready`（布局、当代目录及主身份可信，允许接流）与 `/status`（副本、根代、源状态、覆盖率、积压、最近成功核验年龄、预算用量）。Router 不把“端口可连接”当作可加分，主动探测和请求内超时各自生效。健康通道不在每个请求上访问 Master。索引全挂不等于 Store 挂；Store 故障时不能保证数据可用或原 TTFT。

### 6.2 Master 换主、分区及地址切换

- 由部署系统提供可信主发现/旧主隔离和白名单映射 `leader RPC identity → admin_base, pub_endpoint, backend_id`。后台核对 [Master `/health`、`/leader`][health] 的 `service_ready、role、leader_address、view_version`。HTTP 200 或 `status=ok` 不等于已是可读主；`leader_address` 不是 Admin URL，不能照搬 daemon 启动时从 host 拼固定端口的做法。非 HA 部署用明确配置的主身份和重启代次；不能判定时停用，不伪造任期。
- 发现主视图冲突、旧主隔离未知、主动摘除或身份有效期耗尽：停止池加分、新预热和普通核验，增加本地根代，关闭旧订阅/连接、拒收旧在途结果；保留受限控制探针。路由继续，数据面按原故障机制执行。`master_epoch` 是部署可比较的主身份与任期标识，进程本地重连号另存，不能把两个副本的本地序号当全局任期。
- 确认新主后先建立新订阅和有界线索队列，校验段身份、状态和有效切片映射，做真实已知样本的 Admin 与引擎读取对拍，再使新根可用。旧任务执行器必须重绑当前 Master/Admin 并确认旧执行者已隔离；不能证明时停发复制，仅允许受控查证。旧任务超时不说明底层未成功，禁止无条件重提。
- A 仍能访问旧主而 B 已换主时，Router 按可信部署视图校验响应；不相符拒用。无法提供外部可信主身份或分区隔离时，宁可两份都不加分。只靠 `/leader` 自报或客户端检查无法保证分区中的旧写者被存储层拒绝；本设计不声称修复 Store 的强一致性。

### 6.3 冷启、追赶与防恢复雪崩

1. 两副本错峰启动；订阅先于热键重验。没有可信全量快照，不在启动或故障恢复路径调用 `/get_all_keys` 全扫。进程重启后只把保留的匿名摘要清单（若启用）当排队线索，不恢复位置正位。Master 备机追赶、KVCM 账本恢复、索引重建是三件不同的事。
2. 冷副本接收两路请求热键样本、普通写入、READY 和 miss，按自己半份预算的 10%→25%→50%→100% 逐档恢复；每档连续两个观测窗内 Master 前台尾延迟与超时未超门槛才升档，否则退档并加抖动。先验证目标热集，之后才收冷键。旧副本在新副本通过影子检查前保持可用；不得在滚动更新中让两个进程占同一预算槽。部署保证每槽唯一，无法保证时新进程从零额度启动，等待旧实例退出或配额显式拆分。
3. 主身份和样本通过但热集未恢复时只供影子查询；其余副本也不可用则走基础路由。恢复时先 1%→10%→50%→全量，分别记录恢复到能应答、首次有效读、热集达标的耗时。未观察过的冷键可能一直未知，不承诺全量恢复时间。若可用核验速率 `μ` 长期不高于新增/刷新需求 `λ`，不会自然追平；先缩小热集、告警并维持旁路。
4. 后台排队、线程池、探针和数据面资源隔离。总预算使用 `Σ实际发送 ≤ G×窗口 + 两份桶深之和` 检查；恢复、重试、影子流量均在内。禁止两份各拿全池预算，禁止将旁路请求转成在线补查。故障时监测重算 token、排队与 TTFT，给 gateway 报信号，不自行拒绝已准入请求。

## 7. 现有代码改造清单与第三阶段实测验收

### 7.1 未来改造清单（本阶段不实施）

下表路径相对 `kvcm/kvcm/`；新增文件为建议拆分，保留现有 `Prefix × InstanceId` 的通用语义，不把 PoolKey/段名扩散到 Router 或公共 `KvOps`。

| 文件 | 动作及验收重点 |
|---|---|
| `engines/vllm/keys.py` | 复用 `KeyComputer`，新增部署指纹、全摘要链入口、严格反解析/往返校验和物理序号映射；校验 seed、F、模板，不靠离线镜像猜键。 |
| `instances.py`、`api/watcher.py` | 目录增加不可变版本、反查和换代发布；将占位的 `InstanceWatcher` 接到部署注册，校验实例代次、rank 唯一、段和端点同名。`engines/vllm/topology.py` 的演示探测不充当生产权威。 |
| `backends/mooncake/admin_main.py` | 保留 `segment_id/client_id`、介质和逐键错误；暴露按真实行长切出的批迭代器、限读与统计，解耦严格 READY 断言和索引逐行处理。 |
| `backends/mooncake/http_admin.py`、`daemon.py` | 将健康/主身份核对、地址解析、客户端换代和超时资源隔离接到任务与索引装配；保留旧静态配置的显式非 HA 模式。不开索引时原行为不变。 |
| `api/events.py`、`task_engine.py` | 保留按实例 READY，增加来源登记、队列满/投递失败指标；接新提示入口、目标代次、在途合并、预算和过期检查。`_on_ready` 只在完整核验后调用；查询不触发保活。 |
| `api/grpc_server.py`、`../proto/kvcm_intent.proto` | 新增隔离的 `SubmitIndexHint`、区间与代次字段，校验上限和调用身份；按仓内流程重生成 `api/pb/` stub，兼容旧 `SubmitIntent/GetTask`。 |
| `flows/promote.py`、`flows/prefetch.py` | 前者分出提示专用 DRAM-only 路径，不自动 promote；后者复用提交、等待、超时排空和 abandon 纪律。提示过期、全在目标、无来源分开统计。 |
| `ops/base.py`、`ops/types.py` | 增加可选的逻辑缺片提示能力与结果类型，明确不支持时跳过；不传后端端点和物理键，不要求其他引擎适配。 |
| `backends/mooncake/backend.py` | 由完整 `verify_plan` 派生受限 `submit_plan`，合并同键、逐段容量和在途预留；整体验证、冲突观察、任务恢复都沿用完整目标计划。按实际在飞任务限制提交，不一次生成无界协程。 |
| `ledger.py` | 按 handle 增加版本化计划头、布局和代次、预期提交序号集合、实际提交序号到任务号映射和提交封口状态。只存可重算标识，不持久化搬运地址。旧记录仍走原规则。 |
| 新增 `index_service.py`、`index/config.py`、`index/directory.py` | 只读副本独立入口、角色与预算槽、根切换及后台探针；不实例化写客户端或运行任务恢复。 |
| 新增 `index/table.py`、`index/matcher.py` | 分片定长槽、修订票据、时间轮、两段 CLOCK；单遍掩码、连续长度与范围编码，纯函数用慢速集合实现对拍。 |
| 新增 `index/events.py`、`index/reconcile.py`、`index/budget.py` | ZMQ 双源适配、流代次和 gap；Q₁/Q₂、去重、过期回复保护、HTTP 多维令牌桶、实际并发跟踪。 |
| 新增 `api/index_http.py`、`index/metrics.py`、`engines/vllm/read_feedback.py` | 两个查询、热键批次、miss、健康与状态入口；实际读结果适配和非阻塞双投。热键输入仅含布局、全摘要和有界频次，不能置位。 |
| 外部 Router、引擎观测接入、部署与 `kvcm/tests/` | Router 实现预算切备、校验、旁路、唯一预热；引擎提供实际消费结果，运维提供两故障域、代次清单与监控。增加协议夹具、模型对拍、事件乱序、恢复及压测工具。不能只改 KVCM 内部就声称端到端接通。 |

**恢复兼容性是实施前置条件。** [目前 `rebuild()`][rebuild] 以完整前缀重算计划，`len(all_rows)!=len(plan)` 即跳过部分提交。若 512 把键实际只需补 1 把，不能按旧规则恢复。新记录先持久化期望提交序号，实际收号逐项登记，全部返回后封口；封口后按提交集合恢复轮询，按完整集合检查 READY。未封口、未知任务号、超时或代次不符只能重新观察，不盲目重发或补报 READY。遇同键提交冲突，先核验对应目标而非视任务失败为全局缺失。旧账本迁移必须兼容仅有整计划的记录。

建议实施顺序：① 离线键与匹配契约对拍；② 两份只读影子服务和全局资源限制；③ 切备及真实 miss 闭环；④ 只启亲和打分；⑤ 精确预热和重启恢复通过后按小流量放开。分离 `index_read_enabled`、`index_affinity_enabled`、`index_prefetch_enabled`、`index_background_enabled`；任意阶段可先关预热、再关加分和查询，保留现有业务读链。回滚时已在途任务继续记账核验，不强删副本。

### 7.2 对照组、量测与门槛

以下为第三阶段**拟用验收门槛**。先以目标部署采集实际 `λ_peak`（请求/s）、物理键写入/s、长度分布、切片数、请求热集、主机配额和 Master 前台基线；没有实测输入不得宣称现网达标。固定相同镜像、并发、到达序列、预填池和网络条件，对照 **无索引 / 影子不选路 / 只选路 / 选路加精确预热**。每档预热后稳态至少 30 分钟、重复 3 次；负载从 0.5×、1× 到 1.5×观测峰值，最后一档只验保护和退化，不要求收益。覆盖 8 实例、实际固定 F；额外 F 档另起独立部署，不混布局。测 1、64、256、上限块数，公共超热头、分支、均匀冷流、随机单片缺失和持续驱逐；至少一次跨满容量淘汰与滚动重启。

真值分三时点：可控插入/复制/驱逐台账得到查询时的物理真值；Admin 交叉核验记录核验时状态；读取返回值、长度和已知字节校验记录消费时真值。确定性回放使用逐片集合慢速判定，注入查询后真实驱逐单列，不把所有读失败算为索引虚报。线上未选候选只用受预算限制的分层抽样，未知单列，不能用已选实例推断全局。稳定热集定义为最近 5 分钟按查询频次排序覆盖 90% 满块访问的摘要，冻结后在下一窗口评估，控制实验保留真值。

| 门槛 | 判断方法和首轮建议通过条件 |
|---|---|
| 正确性硬门槛 | 同一证据快照至少 100 万组随机/边界输入，双接口与慢速判定的前缀、每块掩码、RLE 解码 **0 差异**；旧代有效复活、未知算正、盘/NoF 算 DRAM、缺片报完整、未选中目标触发、假 READY、读取错误字节均为 **0 次**。 |
| 路由热路径 | 1× 峰值正常流量完整决策 P99 **<5 ms**；索引窗口 P99 ≤3 ms，含哈希、编解码、网络和锁等待。单副本故障同次切备或旁路不突破 3 ms 索引硬截止；正常超时旁路率 ≤1%。单独报告长输入超限率，不能剔除慢请求后报 P99。 |
| 可用性 | 两份全挂，已准入请求因索引失败或新增同步 Master 调用数均为 0；与无索引基线对比，基础路由可用性不下降；正常或故障均无等待 READY。数据面自身不可用单列。 |
| 质量 | 稳定热集两份分别验：未知切片占比 ≤5%，本机虚报 token 比 `Σmax(预测−真值,0)/Σ预测 ≤1%`、漏报比 `Σmax(真值−预测,0)/Σ真值 ≤5%`，远端差集逐片精确率 ≥99%、召回率 ≥95%。未知按未报纳入召回；零分母记 N/A 并补充有正例样本，不作通过。 |
| 后台保护 | 任意 1 s/60 s 窗键、GET、字节和峰值实际在途符合 §5–6 双份上限；实测记录超限响应，存在持续超额不得上线。对照无索引，同负载 Master 前台读写 P99 增幅各 ≤5%，新增续租超窗 0 次；1× 稳态热键首次定位 P99 ≤正 TTL 的一半，队列无持续增长。 |
| 资源与效果 | 进程稳态 RSS ≤配额 80%，故障/换代峰值 <90%，无 OOM；满载捕获锁等待、GC、队列字节、每键响应、每份 RPC。真实重复前缀组，相比无索引跨机总字节（含预热）或 TTFT P99 至少一项改善 ≥5%，另一项恶化 ≤2%，吞吐下降 ≤2%；无收益或资源放大则保持影子/只选路，不自动放开预热。 |

上述时延为验收目标，真实网络、API 负载和 Python 开销均待测。记录 P50/P95/P99、样本量与各轮差异；单独报告单副本恢复首次有效读、重建后热集连续两个 60 秒窗达标的实耗时间，不预设恢复 RTO。

### 7.3 故障注入矩阵

| 故障和交错 | 期望行为与验收观察 |
|---|---|
| A 断网/卡住/晚回更长前缀，B 健康 | 本决策只用 B 或旁路；迟到 A 不改路由、不重复发意图。记录请求内切流 P99 和单次决策最多两次索引调用。 |
| A/B 同停、负载突增、双冷启 | 健康+负载直通，0 同步回源；半额空桶错峰重建、无全量键扫描，无恢复流量越界。 |
| Master 批次 40→42、重用端点序号归 1、丢 READY 无 gap | 缺口隔离旧回调；热键按预算重验；即使没有跳号也能靠过期撤销陈旧位置，记录未发现键占比。 |
| A 有完整块、B 缺一片，READY 后 B 该片无事件被驱逐 | B 不跨洞；下一次 miss、核验或 TTL 失效，最晚旧证据到期后不得沿用；A 不被整块清空。 |
| 修订 7 在途、撤销至 8、旧正回复、槽复用、迟到补发 | 老票据不能写新槽；补发只触发重验。真正新写经新票据恢复，不能被无限期负缓存挡住。 |
| 实例重启同 IP/同段名、rank 顺序交换、端点重复 | 代次不符即不计本机；目录歧义冻结相关资格，直到重新登记并对拍；不向旧目标提交。 |
| Master 换主、旧主仍可访问、Admin/PUB 地址不同步 | 切根、拒旧答、暂停复制与加分；确认新主任期、段和小样本后渐进恢复。无法确认主身份时保持旁路。 |
| Admin 超时但线程仍跑、短回、非法键、仅盘/NoF、局部 `ok=false` | 不提前释放并发、不把错误写成不存在；有效行可更新，错误行未知；不走有副作用的读接口替代。 |
| TP 跨源拼齐、单片失败、同键多目标竞争、部分提交后重启 | 只补最终目标的确认缺片；未封口只观察，封口按子集恢复、按全量核验。任务失败或部分成功不能触发整条 READY。 |
| 读到过期地址、超时、短读、校验不符；关闭预热/关闭索引 | 实际数据面拒绝错误消费，反馈不误删他处；关闭开关不影响基础路由，旧在途任务仍落账。 |

**评审后的第一步**：用部署镜像提供一条实际满块前缀的 token、完整摘要、各切片原键、Master 帧、Admin 位置、READY 和真实 miss 样本，先验证身份链，再由前台无索引基线反推预算。以上门槛若因预算与热集物理冲突而不成立，应明确报告覆盖缺口，不能用扩大回源、延长陈旧时间或修改 Store 作为隐性补偿。

[d8]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/design/D8-joint-scheduling.md#L99-L101
[slo]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/docs/features/slo.md#L61-L66
[tree]: https://api.github.com/repos/kvcache-ai/Mooncake/git/trees/719735896c86b56fabec6cf3e825fb2ea640597a?recursive=1
[batch]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_admin_service.cpp#L995-L1067
[query]: https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-conductor/src/prefixindex/prefix_indexer.cpp#L550-L612
[evict]: https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-conductor/src/prefixindex/prefix_indexer.cpp#L151-L184
[release]: https://github.com/kvcache-ai/Mooncake/commit/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c
[main]: https://github.com/kvcache-ai/Mooncake/commit/d12b24a770cff4ce4823dc354471e217bd9ea1cd
[exe]: https://github.com/kvcache-ai/Mooncake/blob/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c/mooncake-conductor/CMakeLists.txt#L3-L100
[http]: https://github.com/kvcache-ai/Mooncake/blob/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c/mooncake-conductor/src/kvevent/event_manager.cpp#L1022-L1108
[parser]: https://github.com/kvcache-ai/Mooncake/blob/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c/mooncake-conductor/src/kvevent/object_key_parser.cpp#L225-L277
[remove14]: https://github.com/kvcache-ai/Mooncake/blob/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c/mooncake-store/src/master_service.cpp#L11561-L11589
[remove-main]: https://github.com/kvcache-ai/Mooncake/blob/d12b24a770cff4ce4823dc354471e217bd9ea1cd/mooncake-store/src/master_service.cpp#L12872-L12909
[cpu14]: https://github.com/kvcache-ai/Mooncake/blob/e1ea5d31bb5e46ff2df9f90e7c2fbaf52fcdee8c/mooncake-conductor/src/prefixindex/prefix_indexer.cpp#L698-L737
[cpu-main]: https://github.com/kvcache-ai/Mooncake/blob/d12b24a770cff4ce4823dc354471e217bd9ea1cd/mooncake-conductor/src/prefixindex/prefix_indexer.cpp#L1109-L1140
[llmd]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/docs/research/llm-d/architecture.md#L56-L71
[rc]: https://github.com/vllm-project/vllm-ascend/blob/f2f74a16c3c50a76f4349d807918e83edec1e35c/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/config_data.py#L114-L124
[asc]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/metadata.py#L163-L173
[vhash]: https://github.com/vllm-project/vllm/blob/027b6f3a22f40b057474f053278e6323d81462b9/vllm/v1/core/kv_cache_utils.py#L97-L100
[keys]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/kvcm/engines/vllm/keys.py#L261-L321
[intent]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/proto/kvcm_intent.proto#L5-L34
[promote]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/kvcm/flows/promote.py#L151-L222
[pub]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/kv_event/kv_event_publisher.cpp#L225-L373
[ready]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/kvcm/api/events.py#L108-L193
[admin]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/kvcm/backends/mooncake/admin_main.py#L270-L302
[health]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_admin_service.cpp#L478-L530
[rebuild]: https://github.com/5x8-40/lake/blob/fb536532db39687ca244749ac69bb21e106d2678/kvcm/kvcm/backends/mooncake/backend.py#L898-L968
