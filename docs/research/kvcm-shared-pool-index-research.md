---
cursor:
  subagentId: "bc-9be89475-261d-5090-874c-e15bc240f48c"
---
# KVCM 共享池索引调研：从块摘要到实例位置

KVCM 已经会检查一段 KV 是否到了指定实例。Router 问的是另一个问题：同一条请求发给不同实例，各能从本机 DRAM 连续读多少？逐个调用现有预热检查既增加 Master 负载，又可能改变副本状态。

## 一块 KV 在三处叫什么

| 位置 | 标识和用途 |
|---|---|
| vLLM | `hash_block_tokens` 把父摘要、本块 token 和额外输入一起散列。匹配从第一块开始；相同文本接在不同上文后通常得到不同摘要 |
| vLLM-Ascend / Mooncake | `PoolKey.to_string` 将模型、并行维度、缓存组、角色、类型和块摘要拼成对象名。一个逻辑块可对应多个 `head_or_tp_rank`，Master 按对象名管理副本 |
| KVCM | `engines/vllm/keys.py` 的 `KeyComputer` 展开物理键，`build_plan` 按 rank 找目标段。`InstanceDirectory.locate` 给的是实例的有序端点；`ledger.py` 的 `prefix_key` 标识整段任务。两者都没有记录每块当前落在哪些段 |

这里最容易接错的是哈希格式。`hash_token_block_chain` 复现引擎的完整摘要，而引擎事件可能只带低 64 位。后者还原不了池里的对象名。不同 vLLM-Ascend 镜像的模板也有差异，例如有的版本写入 `@pcp:0`。接入时要取同一条真实请求的 token、摘要、池对象名和段列表，逐片核对。

引擎另管本地 HBM。vLLM-Ascend 的 `lookup_scheduler` 探测外部命中后，worker 还要实际读取。即使池内每片都在目标 DRAM，也不能按 HBM 命中计算。Lake 远期由存储池统一管理 HBM 的假设在这里不成立。

## Mooncake 能告诉我们什么

以下按 KVCM 目标版 `v0.3.13.post1` 核对。

| 入口 | 能看到什么 | 用于维护索引时的限制 |
|---|---|---|
| Master ZMQ 事件 | 打开 KV 事件并保留 `object_key` 后，可收到写入和移除的对象名 | `ParseSeqHashFromObjectKey` 只认纯数字或十六进制整数。Ascend 复合键的 `seq_hashes` 可能为空，原键能解析出切片，却没有副本端点 |
| `BatchExistKey` | 对象是否可读 | 命中会授租，且没有位置 |
| `GetReplicaList` 及批量接口 | 可读副本描述 | 授租、累计命中，启用 `promotion_on_hit` 后还可能把盘上的对象提回内存 |
| Admin `GET /batch_query_keys` | 按已知键列出内存端点以及盘、NoF 副本 | `BatchGetReplicaListForAdmin` 不授租、不计命中，适合后台定位。HTTP 入口查 `default` 租户，端点健康还要结合目录核对 |

**为什么订阅事件仍需查位置？** 假设甲、乙各有一份，甲驱逐后乙仍在。`PublishKvRemovedAfterEvict` 不一定发移除事件，`CopyEnd` 也没有逐目标的完整通知。即使订阅没有丢包，索引也可能一直认为甲有副本。

KVCM 的 `PromoteFlow` 能核验目标，`TaskEngine._on_ready` 再通过 `EventPublisher` 补发 `BlockStored`。它只覆盖经过该流程的任务，队列满时还可能漏发。普通新写靠 Admin 首次定位，热点靠抽查和读 miss 修正，能覆盖多少取决于 Master 的剩余容量。

## 参考实现的取舍

| 实现 | 可借鉴的做法 | 共享池还缺什么 |
|---|---|---|
| Mooncake Conductor `PrefixCacheTable::Query` | `v0.3.14` 已能按请求顺序查摘要表，逐实例和 DP rank 统计连续命中 | 共享 CPU 持有者集合非空就算池命中，区分不了目标 DRAM 是否有全套 TP 切片。目标版 post1 只有设计文档 |
| llm-d `InMemoryIndex`、`prefixAccumulator` | 从块查持有者，再按候选分别累计连续长度 | Pod 级存在还要细分到切片和目标段 |
| SGLang `RadixCache._split_node`、`evict` | 压缩公共路径，用引用保护祖先，优先回收叶节点 | 池可以独立驱逐中间块，事件又缺父链，按树重建反而多一道工作 |
| Dynamo `ThreadPoolIndexer`、`CursorState::observe` | 按来源处理写入顺序，识别序号跳变 | 不同发布者的序号无法比较；一次 READY 和一次驱逐谁更新，要重新查位置 |
| Tair `MetaSearcher::PrefixMatchBestLocationImpl` | 区分对象存在和位置可用，遇不可用块停止累计 | KVCM 只维护选路提示，读失败时应撤掉相关位置的判断，副本删除由 Store 处理 |

## 实测先看两个成本

1. **定位成本。** 每份索引每秒新见 `W` 个物理键，另有 `H` 个热键每 `T` 秒刷新一次，两份独立查询约需 `2 × (W + H/T)` 键/秒，再扣除重叠。`MainlineAdmin.batch_query_keys` 按编码后请求行长度切批，实际 HTTP 次数和响应字节要从各批统计。预算不足时记录位置未知的比例。
2. **复制成本。** 在相同请求和写入、驱逐序列下，分别测只选路和选路加预热。对比本机连续长度、目标缺片、实际读取结果和含复制在内的总跨机字节。把查询后发生的真实驱逐单列，避免把每次读取失败都算成索引误报。

## 参考

- [Mooncake v0.3.13.post1：事件编码](https://github.com/kvcache-ai/Mooncake/blob/v0.3.13.post1/mooncake-store/src/kv_event/kv_event_publisher.cpp)
- [Mooncake v0.3.13.post1：副本查询与驱逐](https://github.com/kvcache-ai/Mooncake/blob/v0.3.13.post1/mooncake-store/src/master_service.cpp)
- [llm-d：前缀匹配与事件处理](llm-d/architecture.md)
- [SGLang：HiRadixTree 与分层缓存](sglang/hicache.md)
