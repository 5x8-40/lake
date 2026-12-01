# Sleep Mode 与 P/D/混部角色切换

> 场景：一台 8 卡机器，预置 P TP8、D DP8、混部 DP2TP4 三种形态，分时复用同一组 8 张卡。
> 同一时间只有一个形态 active；另外两个 sleep。KV 留在本机 Mooncake 池；权重从远端同形态实例 P2P 拉。
> 范围：引擎侧可行性探索，不先写进 kvcm 设计。
> 源码：`3rdparty/vllm-ascend` @ `63800d26`（2026-11-28）。

## 0. 结论

1. 三种形态各自独立部署，同一时间只有一个 active。
2. 源形态把完成的 KV block 存到本机 Mooncake 池。decode 增量要 `save_decode_cache=true`，否则池里只有 prefill 段。
3. 目标形态先 wake weights，从另一台机器的同形态实例拉权重；再 wake kv_cache，从本机池读。
4. sleep 用 `level=2`，`sleep_mode_extra_cleanup=false`：参数丢弃，ACL 图和 HCCL 组保留。
5. sleep 必须传 `reset_connector=false`。默认值会把整个池清空。

要补的工程改动：

- 本机三形态的 sleep/wake 编排；
- 给 `reload_weights` 加一条走 Netloader 的加载源；
- sleep 前调用 connector 的 drain。

不采用：

- 本机 engine→engine 权重 D2D；
- 任意 P/D 跨形态权重加载；
- 本地盘作为权重主路径。

## 1. sleep 做了什么

参考 <https://docs.vllm.ai/projects/ascend/en/latest/user_guide/feature_guide/sleep_mode.html>，以及：

- `vllm_ascend/device_allocator/sleep_mode_backend.py::CaMemBackend`
- `vllm_ascend/device_allocator/camem.py::CaMemAllocator`
- `vllm_ascend/worker/worker.py::NPUWorker.sleep` / `wake_up`

`CaMemBackend.suspend` 调 `CaMemAllocator.sleep(("weights", "runtime", "cudagraph"), discardable)`，只处理 NPU 上的 memory pool，不动 Mooncake connector/segment，也不释放进程的 host DRAM。

Ascend 侧实际只分配了两个 tag：`load_model` 用 `weights`，`initialize_from_config` 用 `kv_cache`。`runtime` 和 `cudagraph` 是从上游 `CuMemBackend.suspend` 照抄的，Ascend 没有对应分配（`NPUWorker` 覆盖了 `_init_workspace_and_model_runner`；`CaMemAllocator.cudagraph_pool` 直接 `raise NotImplementedError`）。

| 内容 | `level=1` | `level=2` | `level=2` + `sleep_mode_extra_cleanup=true` |
|---|---|---|---|
| 模型权重 | 全部 D2H 备份 | 纯参数 allocation 丢弃；混块和非参数分配 D2H 备份 | 同 `level=2` |
| KV cache | 丢弃 | 丢弃 | 丢弃 |
| ACL graph workspace | 留在 NPU | 留在 NPU | 清空 |
| ACL graph params | 留在 NPU | 留在 NPU | 清空 |
| HCCL 组 | 保留 | 保留 | 销毁 |
| Mooncake segment（host DRAM） | 保留 | 保留 | 保留 |
| Mooncake client 与心跳 | 保留 | 保留 | 保留 |

三件事不在表里：

1. `sleep` 调 `global_te.unregister_buffer()` 注销 Mooncake 传输的内存注册。不影响已存数据，只是这个引擎暂时不能当 RDMA 的源或目标，`wake_up` 时恢复。
2. ACL graph 的显存走 torch 的 graph pool，不经过 `CaMemAllocator`，sleep 碰不到它。所以默认保留，`extra_cleanup` 才释放。
3. `cpu_backup_tensor` 在 `wake_up` 只做 H2D，不清空。释放只发生在 allocation 被 free，或某次 `_put_to_sleep(offload=False)`；而 `sleep` 对已 asleep 的指针走 policy-conflict 分支直接跳过。所以 D2H 备份一旦建立就常驻 host，active 期间也占。

## 2. 本机三形态

| 形态 | 并行 | 每 rank 权重 |
|---|---|---|
| P | TP8 | 1/8 |
| D | DP8，每 DP 副本 TP1 | 完整模型 |
| 混部 | DP2 × TP4 | 1/4 |

三个形态是三个独立进程组，各占 8 卡。同一时间只有一个 active，另外两个进程还在但大部分显存已释放。ACL graph workspace/params 和 HCCL 组仍占一部分（见 §6）。

源形态必须先 sleep，目标形态才能 wake。

## 3. 权重：同形态跨机 P2P

目标形态只找另一台机器上的同形态实例：

- P TP8 ← 远端 P TP8，8 个 rank 各拉 1/8；
- D DP8 ← 远端 D DP8，每个 DP rank 拉完整权重；
- 混部 DP2TP4 ← 远端混部 DP2TP4，每个 TP rank 拉 1/4。

同形态意味着同 TP/DP/layout，shard 一一对应，不需要 reshard。所有 rank 并行拉，不经过本地盘。

### 3.1 实现：Netloader

- `netloader/netloader.py::ModelNetLoaderElastic`
- `netloader/load.py::elastic_load`（目标侧）
- `netloader/executor/elastic_load.py::P2PLoad`（收）/ `::P2PSend`（发）
- `netloader/interaction/elastic.py::ElasticServer`

server 预加载模型，client 校验 `device_id` / `model_path` / `tp` / `pp` 四项一致，然后通过 HCCL 按相同 partition 直接收权重。

改的地方在目标侧，不在 donor：

- **donor 不用改**。`ElasticServer` 在 `load_model` 里创建，起一个 daemon 线程跑 `accept()` 循环，存为 `_target_elastic_server`，从不关闭。已在服务的同形态实例天然可以当 donor。
- **目标侧要加一种加载源**。level 2 回填走 `NPUWorker.reload_weights` → `model_runner.reload_weights`，引擎 RPC 是 `collective_rpc("reload_weights", ...)`。上游 `inplace.reload_weights` 只支持两种源：`weights_iterator`（内核格式，直接 `param.copy_`）和 `weights_path`（走 `get_model_loader(...).get_all_weights`），都不走 HCCL。而 `P2PLoad.load(model)` 是直接 `recv` 到已有参数张量里，属于内核格式就地填充。

所以要做的只有两件：在 `reload_weights` 里加一条调 `P2PLoad.load(model)` 的路径；补 donor 选择（`elastic_load` 的 `sources` 是 `[{device_id, sources:[...]}]`）。

其他路径不适用：`weight_transfer_config` 是 trainer→worker 的权重更新，不是 P/D 引擎之间的协议；`RFork` 是 seed 加载，sleep mode 下被 bypass。

### 3.2 前提

- donor 和目标同模型、同 revision、同 TP/DP/layout；
- donor 节点 alive，且不被 sleep；
- 目标先 `POST /wake_up?tags=weights`，所有 rank 拉完并 barrier，再 `POST /wake_up?tags=kv_cache`。

donor 不可用时从本地盘/3FS 加载，只做 fallback。level 2 不会在 host 保留完整权重；如果要 host 副本 + H2D，得额外常驻一份，省 host 的意义就没了。

## 4. KV：三个引擎连同一个本机池

三个形态各带 Mooncake connector，接同一个本机 `mooncake_master`：

- 同一个 master 地址、tenant/namespace；
- 同一个模型、revision、`block_size`；
- 同一个哈希算法和 `NONE_HASH` 种子。`CacheConfig.prefix_caching_hash_algo` 默认 `sha256`，可复现；`kv_cache_utils.py::init_none_hash` 用它派生 `NONE_HASH`。用非加密哈希且没设 `PYTHONHASHSEED` 时，vLLM 会自己随机生成种子，block hash 跨进程不可复现；
- 每个引擎有自己的 client/segment，不是共享同一段物理 DRAM。

sleeping 引擎的 segment 留在进程内。master 侧靠 client 自己的心跳线程判活（`client_service.cpp::StorageHeartbeatThreadMain` 每 1s `Ping`，`DEFAULT_CLIENT_LIVE_TTL_SEC=10`），该线程在 `MountSegment` 时启动，不受 sleep 影响，所以 sleeping 实例不会被判死。

形态间 TP/DP 不同不影响共池，池按 `chunk_hash` 组织对象。vLLM-Ascend 已有同类部署：[PD-Colocated with Mooncake Multi-Instance](https://github.com/vllm-project/vllm-ascend/blob/main/docs/source/tutorials/features/pd_colocated_mooncake_multi_instance.md)，两个实例共用一个 master，都用 `MooncakeConnectorStoreV1`、`kv_role=kv_both`。

本方案里，源形态推理时就把完整 block 存到池。decode 增量默认不存：`pool_scheduler.py` 在 `is_decoding and not save_decode_cache and not layerwise_offload` 时直接返回 `None`，不看 `kv_role`，所以 D 和混部形态必须显式开 `save_decode_cache=true`。

术语上不用 SGLang HiCache 的 `write_through`，`AscendStoreConnector` 没有这个配置项。准确说法是 block 完成后 put 到池。

## 5. 切换流程

```text
1. 控制面选择目标形态
2. 源形态摘流，等在途请求结束
3. 等在途 step 完成（最后一个 step 的 wait_for_save 会 join 保存队列）
4. 走 sleep-safe drain，确认队列清空
5. 源形态 sleep（带 reset_connector=false）
6. 目标形态 POST /wake_up?tags=weights
7. 目标 8 个 rank 从远端同形态 donor 做 Netloader/HCCL P2P
8. 所有 rank barrier
9. 目标形态 POST /wake_up?tags=kv_cache
10. 确认池里的 KV 可读
11. 路由切到目标形态
```

### 5.1 `reset_connector` 必须传 false

`EngineCore.sleep` 默认 `reset_connector=True`，链路是 `pause_scheduler` → `_reset_caches` → `reset_prefix_cache(reset_connector=True)` → `AscendStoreConnector.reset_cache` → `pool_scheduler.reset_store` → `remove_all(force=True)`，把整个池清空。跟「KV 留在池里给目标形态读」直接冲突。

另一种结果更糟：`KVPoolScheduler.reset_store` 在 `_in_flight_save_blocks` 还有被跟踪的块时返 `False`，一路传到 `_reset_caches` 抛 `RuntimeError("Failed to reset the KV connector cache.")`，sleep 直接失败。

上游 docstring 说「只有 `wake_up` 前权重不变才设 False」。本方案正好是这种情况：权重从同模型同 revision 的 donor 回填，内容不变，KV 仍然有效。

所以是 `/sleep?level=2&reset_connector=false`。

### 5.2 drain

`wait_for_save` 不是控制面 API，只能在 step 边界等它完成；它结尾是 `send_thread.request_queue.join()`，没有 timeout，SDK 卡住会阻塞引擎，不能当容错屏障。

`drain_queued_saves` 有超时和失败语义，挂点也现成：`AscendStoreConnector.drain_queued_saves` 和 `NPUWorker._drain_store_send_queues`。但后者唯一调用者是 `NPUWorker.disconnect_kv_transfer_peers`，而这个方法在生产路径没有调用者（只有 UT），`sleep` 完全不调 drain。

改法是在 `NPUWorker.sleep` 或 sleep RPC 里，释放 NPU 前调 connector 的 drain，不要复用 disconnect——disconnect 会连 `disconnect_all_peers`，把对端也断掉。drain 失败必须 raise，不能继续往下走。

drain 失败或超时：切换失败，源形态不进入 sleep。不承诺回切源形态，源保存链路已经可疑，按故障恢复流程处理。

## 6. level 2、ACL 图、HCCL

### 6.1 为什么 level 2

level 1 把 weights offload 到 host。D DP8 每个 DP rank 持完整权重，所以 D 形态会在 host 放 8 份完整权重，不是一份。这是选 level 2 的主要理由。

level 2 走 `_discardable_parameters`：把所有参数的 storage 放进 discardable 集合，扣掉 `sleep_preserve_parameter_names` 命中的（默认空）。`camem.py::discardable_allocations` 再用 `torch.npu.memory_snapshot()` 映射成 allocation 地址，条件是每个 block 要么 inactive、要么属于这些参数——有非参数张量占着就整块不算。`sleep` 只丢这些 allocation，剩下的 tag=`weights` 分配（quantization scale 之类的非参数张量、混住参数的块）照常 D2H。

所以准确说法是「纯参数 allocation 丢弃，混块和非参数分配仍备份到 host」，不是「所有 weights 都不在 host」。

level 1 也会 discard KV。选 level 2 不是因为 KV 卸载需要它。

### 6.2 ACL 图能复用

前提是权重回填到原参数地址、布局不变，模型结构和 TP/DP 布局也不变。level 2 下权重是从同 rank 的 donor 拉回原地址，布局不变，所以图可以直接复用，不用重新 capture。

### 6.3 两个 sleeping 形态仍占显存

`CaMemAllocator` 只回收自己池里的分配。ACL 图和 HCCL 的显存不在池里，不开 `sleep_mode_extra_cleanup` 就一直占着。所以一个 active、两个 sleeping 时需要的是：

```text
W_active + K_active + G_active + G_sleep1 + G_sleep2 ≤ C
```

权重和 KV 互斥，图和 HCCL 不互斥。门槛是两份图与通信残留，不是 `W_active + K_active ≤ C`。

两条路按切换延迟取舍：

- 留图（默认）：切换不用重新 capture，代价是每个 sleeping 形态都要预留这部分；
- 开 `sleep_mode_extra_cleanup`：sleeping 时几乎不占，但 wake 要重新 capture ACL 图、重建 HCCL 组。重新 capture 只在 `tags is None or "kv_cache" in tags` 时做，所以 `wake_up?tags=weights` 不会触发，延迟落在第二步 wake 上。

这个开关在 `additional_config.rl_config`，是引擎级配置。三个形态是独立进程组，可以分别设。

## 7. 成立条件

1. 三个形态同模型、同 revision；同形态 donor 同 TP/DP/layout。
2. 三形态共用本机 8 卡、同一个 Mooncake master；同一时间一个 active，显存占用满足 §6.3。
3. 源形态先 sleep，目标才能 wake。
4. 远端同形态 donor 保持 alive。
5. 三个本地进程不退出，否则进程内 Mooncake segment 消失。
6. 控制面负责摘流、drain、sleep/wake、权重 P2P、KV 恢复、路由切换。
7. `weight_nz_mode=0`。`NPUWorker.wake_up` 开头就检查，非 0 直接 raise。开 `rl_config.enabled=true` 会自动覆写成 0，同时 `_disable_expandable_segments()`、设 `VLLM_SERVER_DEV_MODE=1`；`/sleep`、`/wake_up`、`/is_sleeping` 路由只在 dev mode 下注册。

`sleep_mode_extra_cleanup` 的判断是 `rl_config.enabled and rl_config.sleep_mode_extra_cleanup`，所以 §6.3 里「开 extra cleanup」也要求 `rl_config.enabled=true`。

## 8. 不做的事

- 本机 engine→engine 权重 D2D：三形态不能同时占卡；
- 任意 P/D 跨形态权重加载：TP layout 不同，Netloader 的校验也过不去；
- 本地盘作为权重主路径；
- 把 `weight_transfer_config` 当成 P/D donor 协议；
- 让 kvcm 实现引擎内部 sleep/wake；
- 重新造 P2P 权重传输。

## 9. 验证通过后 kvcm 加什么

加的是角色切换，不是新的 KV 操作：

- D8 决定 P/D/混部角色下发给哪些引擎；
- D8 维护 active/sleeping 状态，触发 sleep/wake，和路由联动；
- KVT 增加 engine 角色状态；
- D9 记录切换审计、耗时、失败回切、KV 回填命中率；
- KV 复制和保留仍走现有 D2 操作。

kvcm 只做选角色、发切换、看结果，执行在引擎侧。形态转换先在 vLLM-Ascend 侧验证，通过后再进 D8。

## 10. 验收

1. 同一台 8 卡机器上三形态能逐个初始化并 sleep，只有一个 active。
2. 源形态 sleep 后，进程内 Mooncake connector/segment 仍在。
3. 源形态存下的完整 block，目标 wake 后能命中；用 `batch_is_exist` / `batch_get_key_info` 核验，不只看请求成功。
4. `level=2` + `sleep_mode_extra_cleanup=false` 下 ACL 图和 HCCL 组保留。
5. 目标从远端同形态 donor 通过 Netloader/HCCL 拉权重，所有 rank 一把完成。
6. 形参不匹配时拒绝加载。校验是 `ElasticServer.register_handler` 比对 `device_id` / `model_path` / `tp` / `pp`，不符回 `JOIN_NACK`，`elastic_load` 返回 `None`。三形态的 `(tp, pp)` 是 `(8,1)` / `(1,1)` / `(4,1)`，两两不同；DP 拓扑不在校验里，靠控制面选 donor 保证。
7. sleeping 形态的参数 allocation 已丢弃；混块和非参数 weights 池分配仍占 host，ACL 图和 HCCL 组仍占 NPU。
8. sleep 前 drain 失败时，源形态不进入 sleep；路由不把流量打回该实例。
9. 路由不会把请求发给 sleeping 形态。
