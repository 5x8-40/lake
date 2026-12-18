---
cursor:
  subagentId: "bc-9be89475-261d-5090-874c-e15bc240f48c"
---

# KVCM 多实例共享池索引：第一轮调研

2026-12-18（北京时间）｜静态源码与一手设计资料核查，未做实现、压测或部署验证。下文以「事实 / 设计 / 推断 / 待定」区分证据强度。

**先讨论索引要回答什么，再选哈希表或树。** 现有控制面能核验“给定前缀是否已到指定实例的池内 DRAM”，不能回答“所有候选实例各自能连续复用多少”。D8 把后一个问题交给派生视图 KVT；若要进一步让查询结果直接授权读数据，现有事件和核验接口都不够。两种需求的并发、恢复和性能代价不同。

**最影响可行性的事实：池事件不足以还原实例位置。** 目标版 Mooncake 不会从 vLLM-Ascend 复合对象名自动提取块哈希；事件没有副本端点；某地丢了一份副本、另一地仍有时，不能指望收到该地的删除事件。即便事件完全按序送达，也可能一直高估本机命中。应先验证真实事件能覆盖哪些变化。

## 1. 基线：三条路径，三种不同的问题

**版本。** [lake `d9ff04f`][lake] 与核查时远端 main 一致。先对照仓内 [KVCM 与开源方案][survey]、[Mooncake Store][research-mc]、[llm-d][research-llm]、[Tair][research-tair] 等调研，再按源码核对。KVCM [README][readme] 和 [登记表][summary] 的目标是 **Mooncake v0.3.13.post1，`71973589`**（[标签对应提交][release]），不是旧 demo 的 wheel，也不是 lake 锁定的参考源码 `1fc27b62`。以下 Mooncake 默认指前者；其他外部项目用 lake gitlink 锁定版本，链接固定到提交。子模块未在工作区展开，直接读取了上游对应提交；不据此推定现场二进制、开关或实际部署。

| 范围 | 谁知道什么 | 真实调用或设计边界 |
|---|---|---|
| **事实：执行实例** | 引擎管理本实例 HBM/APC。外部池能否复用，由适配器和实际读取决定 | vLLM-Ascend `63800d26` [调度端 `_lookup_external_hit_tokens`][asc-s] 可携带已算 token 数；[worker `lookup_scheduler`][asc-w] 有协调器分支，普通分支按组展开 rank、查 `exists`、检查连续命中，之后才有 [`m_store.get` 和失败块记录][asc-get]。查见不等于装入成功。此为参考版本路径，不是 KVCM 在替引擎取数。 |
| **事实：Mooncake Store** | Master 管租户下对象、已完成副本、介质、端点、租约和任务；不按 prompt 求最长前缀 | [`MetadataShard`][shards] 是一个 Master 内的 1,024 个带锁分片，租户内用对象名查 `ObjectMetadata`，对象组可改变分片路由。不是 1,024 个独立服务。`PutStart` 分配、传数据、[`PutEnd`][put] 完成指定副本；[`CopyEnd`][copy] 按 replica ID 分别验证目标、释放源引用，部分目标可能失败。 |
| **事实：KVCM 控制面** | 以不挂段的池 client 身份执行、核验、记账；知道目标拓扑和任务，不拥有池副本或 APC | [`KvcmIntent`][proto] 只有提交预热和查任务；请求不等 READY。启动时 [`InstanceDirectory.locate`][instances] 把实例映射到 rank 有序端点，[daemon][daemon] 核对 `te_endpoint`；不是块位置表，不含实例上下线事件流。[SQLite Ledger][ledger] 的任务、保活、副本台账、会话也不是前缀树。 |
| **设计：KVCM 管理面** | [D8 §3.1][d8] 的 KVT 投影到逻辑块 × 实例 × 介质，分预测、确认、陈旧、删除。分支引用权威另在拟议的 branch 表 | [D8a §2][d8a] 设想引擎事件、READY、池事件和 miss 反馈合并，常态选路不查 Master，核验异步经控制面；暂按单调度中心，多执行实例不等于多写主。仓内未见已接通的 KVT 匹配服务。`<5 ms` 是 [D8 请求决策环预算][budget]，不是查表实测或可独占预算。 |
| **设计：Lake 终局** | [路线图 P1][plan] 的 Rust 存储控制面统一拥有 L0–L3 位置和 radix，池本地 agent 保护在途引用，Router 读本地镜像 | 终局没有独立引擎私有 APC；池命中不等于 HBM 本地命中。不能把该设计的统一事件源、引用冻结、持久恢复点或 D-direct 保证套给今天的 KVCM。D8 的 L0/L1/L2 是决策环，不是存储层号。 |

### 控制面的实际热路径（事实）

1. [任务入口 `TaskEngine._run_intent`][intent] → `MooncakeBackend.exists`：按配置把 token 满块展开为物理 key，非空且**所有**查询为真才通过；不是求最长命中。短回/错误与明确不存在分开。`false` 也可能是尚无可读副本，不等于已物理删除。
2. [`PromoteFlow._run_to_target`][promote] 先看目标是否已经具备内存副本；必要时提回、等容量、复制和轮询。[`check_promote`][check] 用副本描述查询，按 `build_plan` 核对每个 key 的目标端点；有查询副作用。[复制结束核验 `_verify_missing`][verify] 则走 admin，仅算指定端点的 memory，不把 NoF 当 DRAM。两条检查不是同一个 API。
3. [`_on_ready`][ready] 尝试登记保活，向配置的目标端点补发 [`BlockStored`][events]：`CPU`、DP rank 0、group 0、full attention，无 LoRA。缺端点、队列满或发送失败不推翻 READY；[move 的代码说明][move] 也未接通一删一增。**READY 是一次目标 DRAM 核验记录，不是 HBM 命中、持续驻留承诺或完整变更日志。**

### 查一次，有何副作用？（目标版事实）

| 查询 | 读到什么 / 会改变什么 | 用作索引依据的限制 |
|---|---|---|
| [`BatchExistKey`][exist] | 按分片检查是否有可读副本，命中调用 `GrantLeaseForGroup` | 无位置；周期全扫会改变驱逐条件，还可能影响同组对象。 |
| [`GetReplicaList`][get] / 批量版 | 过滤不可读副本，授租、计命中，配置允许时还可能驱动提回或动态复制 | 适合真实查读；把它当观测流会改变被测系统。[`Client::Query`][query] 从 RPC 发起时计租期；[`Get`][client-get]、[`BatchGet`][batch-get] 完成后仍检查过期。 |
| [`GET /batch_query_keys`][admin] → [`BatchGetReplicaListForAdmin`][admin-impl] | 不授租、不计读命中；HTTP handler 传固定 `"default"`。检查完成状态和无效句柄，但这段过滤没有普通 [`IsReplicaReadable`][readable] 的失效端点集合检查 | 适合已知 key 抽样核验，非读凭证、非全量枚举。KVCM [按编码后请求行 8 KiB 切批][chunk]；各分片分别加锁，整批也不是同一时刻的原子快照。非默认租户不能据此断言缺失。 |

## 2. 从 token 到可用位置：最容易误判的三处

**事实一：有多套“哈希”，不能直接关联。** [账本 `prefix_key`][ledger] 是 model + 整段 token 摘要截取；[KVCM `hash_token_block_chain`][hash] 只取满块，要求 `PYTHONHASHSEED=0`，调用上游哈希时 `extra_keys=None`。vLLM `027b6f3a` [实际键][vhash] 可纳入父哈希、token、LoRA、多模态、cache salt、embedding 等，[外发事件][vwire] 在整数模式只保留低 64 位。vLLM-Ascend [物理 `PoolKey.to_string`][asc-key] 则拼接模型、并行 rank、group、role、family 和块哈希串；[KVCM `KeyComputer`][keys] 按 TP 组合及 `put_step` 展开并映射端点。**一条事件不一定对应一个物理对象，一个短哈希也不是读取授权。**

**待核验的兼容边界。** 逻辑复用域至少要辨别模型及 revision、共享范围、影响 KV 的额外输入、块长、哈希算法与种子；物理可读性还取决于池、布局版本、精度及切分方式。实例代际属于位置，不应无条件并入跨实例共享键。当前 [daemon][daemon] 按启动参数固定一个 `KeyComputer`，[`rebuild`][rebuild] 也明确假定单模型、单 TP 组合；不能因为 intent 含 `model_id` 就认定支持多模型混用。可先用同一输入对拍引擎、事件和池对象，再逐项改变上述字段，检查哪些组合必须拒绝复用。

**事实二：同叫 publisher，能力随版本变化。**

- `71973589` 的 [`KvEventConfig`][evt-cfg] 默认 `enabled=false`、`emit_object_key=true`；[未编入时的 stub][evt-h] 总关闭。`EventKind` 只有 stored / removed。仓内资料提到的 `cleared` 不宜当本版保证。[`ParseSeqHashFromObjectKey`][parser] 只接受整串十进制或 `0x` 十六进制 u64。对 `model@dcp:…@…@hash`，[`PublishBatch`][evt] 默认可带原始对象名，但 `seq_hashes` 为空；关闭原始键则会跳过。模型、块长、token、父哈希等字段为空，未给目标 segment。队列满时[丢最旧并留序号缺口][queue]；跳过无法解析的键和 KVCM 在入队前放弃补发，不能只靠跳号发现。
- 该版 [`PublishKvRemovedAfterEvict`][evict] 仅在对象已无有效元数据时发删除，`CopyEnd` 没有逐目标 stored。锁定参考版 `1fc27b62` 有 [`SyncKvObjectState`、介质差量和 tenant epoch][new-evt] 及 [`BatchProbeKey`][probe]，仍不能把“某介质存在”解释成“某实例的某 rank 在指定端点”。上述接口差异需以部署版本复核。
- [Mooncake Conductor 官方设计][conductor] 是**另一层**：引擎事件结合注册信息，按模型上下文和实例维护 prefix map，`/query` 返回实例、介质和 DP 命中统计。文档说明解析 vLLM 事件；此处仅作设计证据，未证实它可直接消费这些复合键或已经部署。

**推断三：前缀、位置和可读性应分别判定。** 对满块全注意力，令 `Sᵢ` 为第 i 块在本次布局下所需的全部物理分片，`B` 为块长。逐候选执行单元（实例及实际可调度的 DP worker）分别求：

- `H`：该执行单元从头连续拥有 HBM 证据的长度；`D`：从头连续满足目标 DRAM 映射的长度；`P`：从头连续、每块各必要分片在共享池中至少有一份可访问副本的长度。`D` 不能由“同机有任意 rank”推出，`H` 不能由 `D` 推出。
- 混合路径要按块检查允许来源的并集，再取连续长度；对每个块先检查分片是否齐，再折叠到实例，保留来源与预计传输量。**不是**将 H、D、P 相加，或必然取三者最大。管控侧可做 rank 完整性核对，仅向 KVT 投影聚合结果；丢失单分片时，需能反查哪些聚合声明受影响。
- 例：实例 A 的 HBM 只有块 1；池里只有块 2、3，块 2 的两个必要分片分别在 A、C，块 3 齐。则 A 的独立 `H=B, D=P=0`；若适配器允许从本地前缀后跨机补齐，最多可到 `3B`，其中块 2 不是本机 DRAM 全命中。若块 2 任一必要分片失效，仅可到 `B`；即使块 3 的链哈希匹配，也不能跨洞或据此二分找最长前缀。若适配器只能从头查池，混合收益还会消失。
- 边界：[DeepInfer 设计][deep] 将主 KV 和 SWA 分两池，主块连续且分片齐备、窗口 checkpoint 与允许重放分别判断；[Store 仍为骨架][skeleton]。不能把“每个组每块皆存在”或“命中块数 × B 就是可跳算 token”推广到所有模型。

## 3. 参考实现与候选取舍

下表左列是代码事实，右列是面向本问题的推断，不是性能排名。

| 实现、版本、可回溯机制 | 可借鉴处与不宜照搬之处 |
|---|---|
| llm-d Router `abb404ef`：[InMemoryIndex.Add / Lookup / Evict][llm-map] 维护请求键→Pod、引擎键→请求键，按 key 限制 Pod 数；[`matchMaterialized` / `prefixAccumulator`][llm-match] 按 Pod 和介质跟踪连续链 | 适合链哈希已存在、删除只给引擎键的系统。热点键的持有者列表可能被截断；查到条目还要判各候选连续性，不能把“任意 Pod 有”算作目标 Pod 有。它不证明池内各 rank 齐全。 |
| Dynamo `705796fc`：[`ThreadPoolIndexer`][dyn-thread] 对普通 worker/DP 源固定写队列；[`BranchShardedIndexer::find_matches`][dyn-branch] 在浅层维护活跃 worker，越过深度边界再派发后缀；[`CursorState::observe`][dyn-cursor] 区分初始、连续、缺口和旧事件 | 写入顺序与查询分片可以分开设计。按来源串行不解决跨来源因果；共享长系统提示会压热浅层，分支锚点和删除传播也有成本。不能据源码存在推断默认开启或一定更快。 |
| SGLang `55cc90b5`：[RadixCache._match_prefix_helper / _split_node / inc_lock_ref / evict][sg] 部分匹配可分裂节点，引用保护祖先，选择可驱逐叶 | 压缩路径和引用保护适合引擎内。查树本身可能改树；独立对象池可以先丢中间块，且路由视图没有物理引用权，不能直接依赖叶驱逐不变量。 |
| Tair KVCache Manager `934c03dc`：[MetaSearcher::PrefixMatchBestLocationImpl][tair] 批取 location map，按策略选可服务位置，遇无可用位置即停，并可提交无效位置清理；另有按 host、SWA、Mamba 查询 | 将“存在”与“可服务”分开很有用。其 MetaIndexer 是自身管理的目录；KVCM 的派生投影不能仅凭一次 miss 删共享对象，也不必预设再建权威元数据服务。 |

**候选维度可组合。** 是否自建、选择什么结构、如何扩展是三个问题。

| 候选 | 什么时候有吸引力 | 主要代价 / 反证实验 |
|---|---|---|
| 只用现有引擎查询；另以只读批查作离线对照 | 只关心已选实例能否读，或需建立无 KVT 基线 | 缺跨候选 APC 比较；在线逐请求问 Master 与 D8 常态零 Master RPC 冲突。比较查询放大与选路收益，勿用会续租的轮询充当对照。 |
| 复用现成事件索引，外接池键翻译和核验；或直接做链哈希倒排 | 事件可还原请求键，查询输入已有满块链，位置稀疏 | 需处理反向删除、分片聚合和多源冲突。热门块比较小向量、稀疏集合与位图；位图按实例数付空间，还要解决实例编号复用。 |
| 块级压缩 radix 或浅树 + 后缀分片 | 共享路径长、分叉稳定、能恢复父链；需要按子树汇总 | 事件缺父链或删除成洞要额外处理；测热点锁、节点分裂、孤儿、跨分片读和清理成本。若事件只有对象名，不能靠哈希反推出父链。 |
| 单中心内分区、每路由副本全量镜像、独立分片服务 | 分别针对写并发、读本地性、容量超单机 | 单中心受资源与故障域限制；全镜像放大订阅带宽和内存；远程分片引入扇出和尾延迟。多实例共享本身不要求多中心共识。若要提供受保护的读取句柄，另行评估 Master 原生扩展或权威移交，不能靠复制 KVT 获得。 |

## 4. 并发与故障：用反例检查契约

**设计待证。** D8a 提出 `sourceRank + seq + 时间 + 墓碑`。来源可信度不是时间顺序，跨来源序号不可比。下面是需要候选方案逐条回答的测试，不预设协议。

| 故障交错 | 应验证的结果 |
|---|---|
| `Stored(A,1)` 重复；A 重启沿用地址；旧事件迟到；B 仍持有同块 | 以来源、进程代际、序号区分重复与重启；先使 A 旧代失效，不清 B。无可靠代际时需重新登记/核验，不能仅比较进程时钟。 |
| 同一块复制到 B；A 被驱逐；旧 READY 或旧 admin 回复晚到；随即在 A 真正重建 | 限定删除影响的池、介质、位置和代际。旧回复不能覆盖新失效，可比较查询发起时的本地修订号；不能排序时标未知、再核验。墓碑 TTL 过短会复活旧副本，过长会挡住新写；过期本身不是重新确认。 |
| 多 rank 分批写入，某 rank 失败；两个 intent 竞争；超时后复制才完成 | 未齐不发布完整命中；先按物理键及目标核验，按逻辑块发布完整聚合。任务失败不等于目标缺失，abandon 不等于后端取消。并发读不能拼出从未同时成立的强承诺；弱视图只作提示。 |
| READY 后驱逐、断连或租约在传输中到期；worker 返回 miss、超时或短读 | 真正消费须由引擎/Store 完成有效读取，失败数据不可用；区分确失、未就绪、查询失败和传输失败。一次 worker miss 不能证明整池删除。[`Remove(force)`][rm] 可越过租约检查，仍检查未完成副本和复制任务；禁止把 KVT 当锁或据此强删。 |
| 事件乱序、断流、队列溢出、源沉默、重放窗口耗尽 | 可参考 [llm-d `zmqSubscriber.Start`][replay]：有 replay 端点才可请求补洞。不能假设目标版池 publisher 或 KVCM 补发具备完整历史。缺口期间降低受影响来源可信度；无回放可清空该来源、用后续观察及限速抽查重建。另测无跳号的静默遗漏。 |
| KVT 冷启、Master 换主、实例下线再加入 | 区分 [Master 备机快照、追赶与晋升][ha]、[KVCM `rebuild` 恢复在途任务][rebuild]、路由视图恢复。三者无统一截点。快照须有各源水位和代际，缺少一致切点时先视作陈旧；已知键抽查不能发现所有未知键。记录何时恢复可服务、何时恢复命中精度，两者不是一个指标。 |

**并发候选。** 单写者 + 批次发布容易定义一致读边界，但热点会排队；按键分区写 + 版本化读可提高并发，需验证跨分区聚合、反向索引和实例清空不会交叉误删；不可变快照可降低读锁等待，代价是写放大和旧版本内存。可用延迟释放读者、反向删除与新增同键交错压测。即便本地读到一致快照，也不保证远端数据仍在。

## 5. 如何比较：先定真值，再测收益

**推导，不是实测。** `n=⌊输入 token/B⌋`，`u` 为不同逻辑块数，`rᵢ` 为第 i 块要遍历的位置数，`sᵢ` 为必要物理键数，`w` 为候选执行单元数。已有哈希链下，逐块倒排的典型工作量是探测到首洞的块数 **加上** `Σrᵢ`，热前缀可接近 `n×w`；稠密位图交集每块约 `⌈w/机器字位数⌉` 次字操作，另算输出。物理核验键数约 `Σsᵢ`，与请求数、逻辑块数不能等同。常驻内存应分别量 `u×键开销 + 位置关系数×关系开销 + 分片完整性/反向表 + 墓碑/队列/快照`，不能把 D8a 的理想单条字节数当 RSS。

**后续实验建议，未执行：**

1. **对照和真值。** 同一请求、事件和故障时间线，离线用可控的写完成/驱逐/下线日志重建每一刻各候选的真实前缀；在线先影子打分，不改变路由，以抽样 admin + 实例实际 APC/GET 结果交叉验证。分别记录决策时预测、核验时状态、消费时结果；期间真驱逐与索引原本错误分开。线上未选实例若无观测则标未知，不能据已选实例推断全局召回。
2. **覆盖矩阵。** 比较无索引、现成索引、倒排、树/混合；固定模型与键版本、硬件、内存和带宽预算。改变实例数、独立键数、块长、共享深度、单一超热前缀与长尾、分支扇出、TP/层分片、副本数、读写比和驱逐率。叠加上表故障、池事件关/开和重启突发。用同一随机种子复跑并报告样本量和离散度。[仓内负载研究][workload] 可约束到达与长度；只有计费 token 汇总时不能推断块身份、位置或驱逐真值。
3. **正确性与质量。** 首先检查跨模型/布局串用、消费不完整对象、旧代覆盖新代、错误删除他处副本，单列违规次数。对 H/D/P 和可组合路径分别报 `虚报 token 比例=Σmax(预测−真值,0)/Σ预测`、`漏报比例=Σmax(真值−预测,0)/Σ真值`，分母为零报不适用；并报未知覆盖率、实际 GET 失败率和错选代价。预测亲和不计确认命中。
4. **性能与恢复。** 在相同输入速率下报匹配、排队、哈希、完整决策及 TTFT 的 P50/P95/P99，分开报饱和 QPS、事件处理块/s、发布到可见延迟、积压和追平时间、热点分区负载、锁等待、每逻辑块及每位置 RSS、快照峰值、每请求 Master RPC/键数、额外续租与网络字节。故障时测残留假位置时长、恢复到约定精度的时间及恢复流量对正常请求的影响。最终比较实际省下的 prefill、跨机字节和 TTFT，不只看查表吞吐。

## 6. 优先讨论的三个问题

1. **查询契约**：首轮是路由候选排序、预热目标发现，还是要求直接给可安全读取的句柄？是否接受“未知”和保守少报？这是决定要不要改权威方的分界。
2. **证据契约**：首个验证范围是一种已知 vLLM-Ascend 布局，还是同时覆盖异构 TP、DeepInfer 双池和部分命中？能否取得真实的引擎、池、READY、miss 样帧，以及实例代际、原始对象键和端点映射？建议先核对一条前缀从写入、复制到单副本驱逐的完整证据链。
3. **规模与失效预算**：目标执行实例数、活跃块与位置数、峰值请求/事件速率、允许陈旧多久、每次选路和后台核验各有多少预算？有了这些数据再判断是否需分片、镜像、快照或新增事件源，现阶段不锁定实现。

[lake]: https://github.com/5x8-40/lake/tree/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6
[survey]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/research/kvcm-vs-oss.md
[research-mc]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/research/mooncake/kv-store.md
[research-llm]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/research/llm-d/overview.md
[research-tair]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/research/tair-kvcache/overview.md
[readme]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/README.md
[summary]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/summary.md#L15
[release]: https://github.com/kvcache-ai/Mooncake/commit/719735896c86b56fabec6cf3e825fb2ea640597a
[asc-s]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_scheduler.py#L1048-L1075
[asc-w]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1288-L1368
[asc-get]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1660-L1680
[shards]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/include/master_service.h#L1646-L1689
[put]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L4509-L4649
[copy]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L5801-L5972
[proto]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/proto/kvcm_intent.proto
[instances]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/instances.py
[daemon]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/daemon.py#L81-L145
[ledger]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/ledger.py#L1-L69
[d8]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/design/D8-joint-scheduling.md#L198-L249
[d8a]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/design/D8a-scheduling-algorithms.md#L171-L259
[budget]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/design/D8-joint-scheduling.md#L695-L745
[plan]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/00-plan.md#L64-L83
[intent]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/task_engine.py#L535-L564
[promote]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/flows/promote.py#L151-L224
[check]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L1266-L1323
[verify]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L735-L854
[ready]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/task_engine.py#L694-L716
[events]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/api/events.py#L108-L171
[move]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L988-L1013
[exist]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L2798-L2863
[get]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L3626-L3727
[query]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L1211-L1239
[client-get]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L1409-L1413
[batch-get]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L1799-L1808
[admin]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_admin_service.cpp#L995-L1066
[admin-impl]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L3928-L4018
[readable]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L3546-L3567
[chunk]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/admin_main.py#L270-L298
[hash]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/engines/vllm/keys.py#L261-L321
[vhash]: https://github.com/vllm-project/vllm/blob/027b6f3a22f40b057474f053278e6323d81462b9/vllm/v1/core/kv_cache_utils.py#L611-L679
[vwire]: https://github.com/vllm-project/vllm/blob/027b6f3a22f40b057474f053278e6323d81462b9/vllm/v1/core/kv_cache_utils.py#L97-L100
[asc-key]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/metadata.py#L145-L186
[keys]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/engines/vllm/keys.py#L329-L445
[evt-cfg]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/include/kv_event/kv_event_config.h
[evt-h]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/include/kv_event/kv_event_publisher.h#L33-L97
[parser]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/include/kv_event/key_util.h
[evt]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/kv_event/kv_event_publisher.cpp#L225-L344
[queue]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/kv_event/kv_event_publisher.cpp#L172-L184
[evict]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L12855-L12900
[new-evt]: https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-store/src/master_service.cpp#L14664-L14740
[probe]: https://github.com/kvcache-ai/Mooncake/blob/1fc27b6269325e22d7882f290ef63283f65ffda9/mooncake-store/src/master_service.cpp#L3274-L3340
[conductor]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/docs/source/design/conductor/conductor-architecture-design.md
[deep]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/engines/deepinfer/DESIGN.md#L20-L38
[skeleton]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/engines/deepinfer/store.py#L47-L83
[llm-map]: https://github.com/llm-d/llm-d-router/blob/abb404ef86141de1b3eb9347cfc9a66e9ce81583/pkg/kvcache/kvblock/in_memory.go#L78-L253
[llm-match]: https://github.com/llm-d/llm-d-router/blob/abb404ef86141de1b3eb9347cfc9a66e9ce81583/pkg/kvcache/prefix_match.go#L130-L164
[dyn-thread]: https://github.com/ai-dynamo/dynamo/blob/705796fccfffd3f62845c7faf889dfba00858921/lib/kv-router/src/indexer/thread_pool.rs#L38-L74
[dyn-branch]: https://github.com/ai-dynamo/dynamo/blob/705796fccfffd3f62845c7faf889dfba00858921/lib/kv-router/src/indexer/branch_sharded.rs#L722-L800
[dyn-cursor]: https://github.com/ai-dynamo/dynamo/blob/705796fccfffd3f62845c7faf889dfba00858921/lib/kv-router/src/recovery/cursor.rs#L4-L49
[sg]: https://github.com/sgl-project/sglang/blob/55cc90b533cdf4a956bd9e32460c1e1a5829c218/python/sglang/srt/mem_cache/radix_cache.py#L553-L683
[tair]: https://github.com/alibaba/tair-kvcache/blob/934c03dc1f8f5d17a4c17a1cf5a14d745d69dd18/kv_cache_manager/manager/meta_searcher.cc#L1709-L1799
[rm]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L6416-L6447
[replay]: https://github.com/llm-d/llm-d-router/blob/abb404ef86141de1b3eb9347cfc9a66e9ce81583/pkg/kvevents/zmq_subscriber.go#L153-L244
[ha]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/hot_standby_service.cpp#L125-L205
[rebuild]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L898-L947
[workload]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/research/agentic-cache-workload.md
