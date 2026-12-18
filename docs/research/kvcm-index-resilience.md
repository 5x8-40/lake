---
cursor:
  subagentId: "bc-9be89475-261d-5090-874c-e15bc240f48c"
---

# KVCM 索引的稳健性与高可用：故障发生时，谁还能做什么？

2026-12-18（北京时间）｜接 [第一轮共享池索引调研](./kvcm-shared-pool-index-research.md)。沿用 lake `d9ff04f`、Mooncake 目标版 `v0.3.13.post1`（`71973589`）。以下是源码核查和故障推演，不是线上现状、压测结果或恢复时限承诺。

**建议：先保证删掉整份 KVT 仍能做路由决策，再用跨故障域的热读副本减少性能损失。** 这是以 [D8 的 KVT 只提供选路提示][d8] 为前提。索引丢了，允许少算缓存收益；不能让一次查表失败变成全池查询，更不能凭旧位置直接读内存。若需要“查到就保留给我读”，应由管副本和驱逐的权威方提供受保护的读取契约，不能靠把提示表复制三份解决。

## 一、区分四个故障域

| 故障 | 尚可信的事实 | 建议的请求处理与停止条件 |
|---|---|---|
| **KVT 进程宕机、卡顿或版本错误** | 独立的实例健康、能力和负载；引擎和池可能完全正常 | 在决策预算内取可用视图；没有就把亲和信息标成未知，用同一选路函数按健康、负载和成本决策。不等待重建，不同步逐键查 Master。若 Router 同进程也死了，须由仍可服务的 Router 接流量；单独备份 KVT 不够。 |
| **视图活着，事件断流、乱序或根本没发** | 其他来源和其他介质可分别有效 | 限定失效范围：B 的池 DRAM 不可信，不代表 B 的 HBM 或 C 的副本失效。撤掉受影响的命中加分、停止基于它的放置动作，后台修复。未知不是删除。 |
| **KVCM 执行进程失联，Master 正常** | 引擎可按原路径访问池；既有任务可能还在跑 | 不等 intent 回执；冻结依赖执行面的新动作，保活超窗后撤销对应驻留假设。恢复后先查在途结果和目标位置，不能因超时盲目重发。 |
| **Master 无法确认当前主，或某数据端点/分片失败** | 前者不能给出新的可靠池读凭证；后者可能仅影响一个副本。引擎可独立确认本地 APC | 禁止拿历史 descriptor/地址补读。仅在引擎能安全绕开故障池且输入或恢复点足够时，才可能独立执行或重算。真实执行失败触发 F4 按最新状态重新决策，不规定模式降级链。若无健康执行路径或可恢复输入，明确报告失败，不能承诺无损续推。 |

**关键前提：** 负载、成员健康和请求上下文必须不依赖 KVT 才能兑现第一行。若整个集群只能靠高命中率承载当前负载，索引旁路也可能压垮 prefill；要以缺少缓存收益时的有效容量上报 gateway。准入和请求级丢弃归 [gateway][slo]，不由 worker 缩 batch 或丢请求。

## 二、现有能力及其缺口（事实）

1. **重放并非端到端保证。** [llm-d `zmqSubscriber.Start`][llm] 对配置了重放端点的流检查跳号、重置来源并请求补发；没有端点时直接投递。KVCM [`EventPublisher`][events] 队列满可跳过 READY 补发，构造发布器未传重放端点。对照 vLLM `027b6f3a`，[重放端点默认空、缓存有界][v-init]，且[出队后才编号][v-pub]，所以这类丢失**没有序号缺口**。Mooncake [部分副本驱逐][evict] 也未必发事件。两个副本都接到同一条不完整的流，仍会一起错。
2. **有核验原语，未形成持续修复服务。** [D9 §4.1][d9] 热点抽查、差异回写和预算是设计。现有 [目标核验][verify] 对 admin 短回或 `ok=false` 抛 `QueryError`；[该版 HTTP 批查][admin] 固定查默认租户。不能把异常、错租户或一次查不到等同于副本永久删除。`exists` 命中[会授租][exists]，不适合做巡检。现有 [intent 去重][intent] 只覆盖进程内同键在途；[SQLite 与任务恢复][daemon] 不等于跨副本互斥或 KVT 快照。
3. **池 HA 和 KVT HA 分离。** Mooncake [HA、OpLog、快照与恢复开关][flags] 的命令行默认值均为关；[本版 OpLog 要求 HA + etcd][ha-mode]。启用日志跟随后，[备机晋升前检查可追赶的持久日志前缀][catchup]；未启用时会跳过该检查。[Client::ConnectToMaster / SwitchLeader][client] 区分直连与 HA 发现并过滤更旧的主视图，且[可能需要重新挂段][remount]。KVCM 的 [HTTP admin 地址另行构造][admin-url]，不能从 Store 客户端切主推出 admin、事件订阅或引擎也跟着切了。恢复元数据不会复活失去的 DRAM 字节。
4. **读取有最后一道检查，但不是所有路径都保证校验。** Mooncake [`Client::Get`][get] 在搬运完成后仍检查租约；对象 checksum 未启用或无期望值时会跳过校验。vLLM-Ascend `63800d26` 的 [`lookup_scheduler`][asc] 某些查询异常会记日志并返回命中长度 0，不能把这个 0 当作权威删除事实。现场是否能在池故障时及时停止阻塞、完整拒绝失败数据，仍须逐适配器验证。

## 三、最小建议（需要新增或验证）

### 1. 读视图允许丢，读数据不得猜

- 先把 KVT 设计成**可选评分输入**，不返回裸地址、不授租、不维护删除许可。每条证据区分命名空间/模型版本/布局、来源、实例代际、执行单元、介质和有效期。KVCM READY 只代表当时目标 DRAM 核验通过。预测、过期和未知不能算 HBM 命中。
- 执行时按引擎完整键重新定位，检查所需 rank、层、组和有效连续长度，按适配器约束确认读完、长度和完整性，收到过期、短读、超时或缺片时不得消费未验证部分。异步传输失败后需等在途访问结束或隔离缓冲区再复用。若旧地址可以被回收重用，须由存储方保护该对象代际至读取完成，或拒绝旧代访问；路由 TTL 不提供这种保护。
- HA 起点可用**两个互相独立、分处不同故障域的热读副本**，附着于冗余 Router 或独立服务均可。每副本独立消费并记录各源进度，正常每请求读一份，不投票、不取多份结果的最大前缀。进程存活、能做基础路由、某来源可参与亲和打分分别检查。健康检查与摘流不依赖完整索引；同版本解析错误用输入校验、灰度及关闭亲和开关隔离。

### 2. 重建时防旧数据复活

| 故障时序（推演） | 切换与恢复规则 |
|---|---|
| 读副本 R1 卡死；R2 在线但漏了某来源的删除；R1 恢复后迟到返回更长前缀 | Router 按本次请求的决策代次丢弃超时回复；切流只选自身健康且该来源可信的视图，否则该项未知。R1 先旁路追赶、抽查再逐步接流，不把两份位置取并集。 |
| 来源 A 的同代序号收到 40、42；修复中 A 重启复用原地址，新序号从头开始 | 立即标记该来源不完整，水位停在已连续应用的 40。能补 41 才继续同代；代际更换则整体隔离旧代，拒绝旧订阅回调和旧回复。注册不提供可靠代际时，不能凭地址或序号重置认定新旧，需重新登记和核验。 |
| 发起核验时本地修订为 7；其间已收到驱逐，修订为 8；旧“存在”结果晚到，随后真有新写入 | 回复须匹配发起时的来源代际、主视图和本地修订，否则丢弃。不同源序号不可比较，冲突先置未知再查；保留可证明的失效水位，不靠墓碑过期恢复旧值。没有可比版本时，只有新证据才可重新加分。 |
| Master 网络分区；旧主仍能被部分客户端访问；新主恢复但端点尚未挂回 | 隔离旧主连接与在途结果；核对当前主身份、admin 目标、源代际、段映射和实际小样本读取，再恢复池打分与后台动作。无法证明旧主被隔离时暂停危险写操作。选主租约不足以阻止暂停后恢复的旧执行者；需执行端拒绝过期任期，或有等效的单写隔离。 |

**两种重建能力不能混淆。** 有权威快照和可重放变更的源：先订阅并有界暂存 → 取带同代水位 `s` 的快照 → 在旁路应用 `s+1` 起的连续增量 → 检验代际、积压和样本一致性 → 原子替换该来源。缓存溢出、快照损坏或再断档则重来，不把半棵树发布为完整。只有 KVT 自己的旧快照或零散事件时，旧快照仅是待验证键清单；按新事件、真实访问和热点核验渐进恢复。已知键抽查找不到从未观察过的键，**没有枚举或完整日志不能承诺全量恢复**。心跳能识别断流，不能发现静默漏删；需单独设置条目证据有效期和抽查，不能用一次源心跳刷新整表。

### 3. 防止“恢复索引”拖垮服务

1. KVT 不可用时，由路由层新增的同步 Master 查询数目标为 **0**；引擎自身的正常查读单列。丢掉缓存加分不是宣称物理 miss，更不能对每个候选触发一次预热。
2. 控制面按池合并同键、同范围的在途核验，批查并限制队列、实际在途数、键数及流量。若有 `R` 个独立核验者，每个上限 `q`，总压力可到 `R×q`；按故障时仍允许的**总预算**切分，不能让所有重启副本各拿整份预算。优先实际读和已有保活，其次热键修复，暂停投机复制和冷扫描。
3. 遇超时或 Master 切换，减少后台请求，退避加随机抖动，仅留少量探测，成功后逐步放量。[KVCM `_rpc`][rpc] 超时不会中断底层线程；应按真正结束的调用归还并发额度，避免挤满 [保活续租][keepalive] 所需资源。另监控重算带来的 prefill 排队和 TTFT，防止只保护了 Master。

## 四、什么时候值得强一致？

| 方案 | 适用与代价 |
|---|---|
| 可重建多副本读视图 | 接受路线选择偶有偏差、执行端独立验证。读可本地完成，分区时仅保留可信来源；成本是每份内存、订阅流量和重建开销，不能靠副本数量修复源头遗漏。 |
| 少量权威状态强一致，块视图仍派生 | 多个调度进程都可能下发迁移、释放、扩缩时，先解决谁有权执行、任期隔离、操作幂等与结果核对。失去多数派时停相关写动作，基础选路可独立继续；不能把本地任务去重当分布式保证。 |
| 权威目录参与提交、撤销和读保护 | 只有需要线性一致的占用、引用或可读承诺，且所有写入、驱逐和失效都可纳入同一协议时才评估。复制提交、日志持久化、跨分片协调和读新鲜度检查都会增加代价；少数派不能继续发新授权。给不完整事件流加共识，只会一致地遗漏同一事实。 |

参考 [etcd v3.6 保证][etcd] 与[分区行为][partition]：Watch 不是线性一致读，超时也不证明写未提交。即使查到的目录在某一刻准确，查完再读仍存在驱逐窗口。这也是不把每个块直接放入共识热路径的理由。

## 五、先验证哪几件事

- **安全门槛**：注入旧主回复、同地址换代、缺一个 rank、短读、传输中到期、旧执行者恢复。错误消费、旧代复活为有效、无权操作成功均应为零；任何一次都须定位。以实际字节或可控测试标识核验，不能只看返回码。
- **可用性与抗压**：依次切掉一个读副本、全部读副本、只断事件、再分别断 Master 和数据端点。在相同已准入流量下，对比无亲和基线的成功率、完整决策与 TTFT P99、重算 token、Master RPC/键数、真实在途、续租超窗率和队列峰值。D8 的 `<5 ms` 是正常决策预算，不是故障 RTO。
- **恢复质量**：分别记录故障到基础路由可用、首次有效池读取、热点前缀误报/漏报与未知率恢复至约定阈值并稳定的时间。用可控真值区分索引原有错误和查询后真实驱逐；持续测正常、重建并发和分区复合故障。没有输入速率、恢复吞吐与覆盖要求，不报恢复秒数；若增量处理速度长期不高于到达速度，重放无法追平。

**优先讨论：** KVT 全空时，系统能否独立选路、引擎能否及时绕开不可达的池、剩余算力能承载多少已准入请求？这三个问题决定可用性下限；其后才是保留多长重放窗口、要多少热副本，以及哪些操作必须强一致。

[d8]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/design/D8-joint-scheduling.md#L693-L701
[slo]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/docs/features/slo.md#L61-L66
[llm]: https://github.com/llm-d/llm-d-router/blob/abb404ef86141de1b3eb9347cfc9a66e9ce81583/pkg/kvevents/zmq_subscriber.go#L178-L245
[events]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/api/events.py#L154-L193
[v-init]: https://github.com/vllm-project/vllm/blob/027b6f3a22f40b057474f053278e6323d81462b9/vllm/distributed/kv_events.py#L332-L358
[v-pub]: https://github.com/vllm-project/vllm/blob/027b6f3a22f40b057474f053278e6323d81462b9/vllm/distributed/kv_events.py#L476-L525
[evict]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L12887-L12900
[d9]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/design/D9-kv-services.md#L94-L112
[verify]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L744-L785
[admin]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_admin_service.cpp#L995-L1028
[exists]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master_service.cpp#L2798-L2863
[intent]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/task_engine.py#L266-L312
[daemon]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/daemon.py#L174-L278
[flags]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master.cpp#L185-L369
[ha-mode]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/master.cpp#L1442-L1459
[catchup]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/hot_standby_service.cpp#L404-L476
[client]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L635-L718
[remount]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L4800-L4812
[admin-url]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/daemon.py#L95-L117
[get]: https://github.com/kvcache-ai/Mooncake/blob/719735896c86b56fabec6cf3e825fb2ea640597a/mooncake-store/src/client_service.cpp#L1319-L1413
[asc]: https://github.com/vllm-project/vllm-ascend/blob/63800d261ff96fc4cdd985bad5fde897a2de6119/vllm_ascend/distributed/kv_transfer/kv_pool/ascend_store/pool_worker.py#L1369-L1382
[rpc]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/backends/mooncake/backend.py#L247-L291
[keepalive]: https://github.com/5x8-40/lake/blob/d9ff04f7e537d9f1d208737c4e3c6aa0ae77b7e6/kvcm/kvcm/loops.py#L222-L258
[etcd]: https://github.com/etcd-io/website/blob/d9d123fa7a4fb356e453f317f498d17bf22634f5/content/en/docs/v3.6/learning/api_guarantees.md#L82-L137
[partition]: https://github.com/etcd-io/website/blob/d9d123fa7a4fb356e453f317f498d17bf22634f5/content/en/docs/v3.6/op-guide/failures.md#L25-L39
