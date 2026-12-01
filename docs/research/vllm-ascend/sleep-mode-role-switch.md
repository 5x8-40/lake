# Sleep Mode 与 P/D/混部角色切换

> 场景：一台 8 卡机器，预置 P TP8、D DP8、混部 DP2TP4 三种形态，分时复用同一组 8 张卡。
> 约束：同一时间只有一个形态 active；另外两个 sleep。KV 留在本机 DRAM/Mooncake；sleeping 形态不保留权重的参数部分；ACL 图和 HCCL 组保留；权重从远端同形态实例 P2P 加载。
> 范围：引擎侧可行性探索，不先写进 kvcm 设计。
> 源码：`3rdparty/vllm-ascend` @ `63800d26`（2026-11-28）。

## 0. 结论

1. 三种形态各自是独立部署/进程组，同一时间只有一个 active，另外两个睡眠。
2. 源形态把已完成的 KV block 保存到本机 Mooncake 池；decode 增量要 `save_decode_cache=true`，并在最后一个 step 后确认保存完成。
3. 目标形态 wake，从**另一台机器上的同形态实例**通过 Netloader/HCCL rank-to-rank 拉权重。
4. 目标形态再 wake KV，从本机 Mooncake 池读。
5. `level=2` + `sleep_mode_extra_cleanup=false`：权重参数全部丢弃（`sleep_preserve_parameter_names` 命中的除外，默认空），混合/非参数 weights 池分配 D2H 备份；ACL 图和 HCCL 组保留（仍占 NPU，见 §6.3）。
6. sleep 必须带 `reset_connector=false`。默认值会把整个 Mooncake 池 `remove_all`，与"KV 留在池里"直接冲突（§5）。

需要工程补齐：

- 本机三形态的 sleep/wake 编排；
- 把 `Netloader` 的 HCCL P2P 加载接到 level 2 的 `reload_weights`（现有两种加载源是 weights_iterator 与 weights_path，都不走 HCCL）；
- 在 sleep 前增加 sleep-safe 的 KV drain hook（`drain_queued_saves` 已有，但生产路径没人调）；
- 三种形态共享本机 Mooncake 的连接器配置。

需要先算清：

- 三形态共存时，两份 sleeping 形态的 ACL 图与 HCCL 残留仍占显存，见 §6.3。

不采用：

- 本机 engine→engine 权重 D2D；
- 任意 P/D 跨形态权重加载；
- 本地盘作为权重主路径。

## 1. sleep mode 的实际行为

参考：

- <https://docs.vllm.ai/projects/ascend/en/latest/user_guide/feature_guide/sleep_mode.html>
- `3rdparty/vllm-ascend/vllm_ascend/device_allocator/sleep_mode_backend.py::CaMemBackend`
- `3rdparty/vllm-ascend/vllm_ascend/device_allocator/camem.py::CaMemAllocator`
- `3rdparty/vllm-ascend/vllm_ascend/worker/worker.py::NPUWorker.sleep` / `wake_up`

已核实：

- `CaMemBackend.suspend` 调 `CaMemAllocator.sleep(("weights", "runtime", "cudagraph"), discardable)`，只处理 NPU memory pool；
- 不 unmount Mooncake connector/segment，不释放进程 host DRAM；
- 进程不退出时，Mooncake connector/segment 仍在进程内。

### 1.1 三种配置下的资源去向

Ascend 侧只有两个 tag 真正被分配：`worker.py::NPUWorker.load_model` 用 `use_memory_pool(tag="weights")`，`initialize_from_config` 用 `_maybe_get_memory_pool_context(tag="kv_cache")`。`"runtime"` 与 `"cudagraph"` 是从上游 `CuMemBackend.suspend` 的 tag 元组照抄过来的，Ascend 侧没有任何 `use_memory_pool(tag="runtime"/"cudagraph")` 调用点（`NPUWorker` 覆盖了 `_init_workspace_and_model_runner`，不用 runtime 池；`CaMemAllocator.cudagraph_pool` 直接 `raise NotImplementedError`），所以这两个 tag 传进 `sleep` 时是空的。

| 内容 | `level=1` | `level=2` | `level=2` + `sleep_mode_extra_cleanup=true` |
|---|---|---|---|
| 模型权重（tag=`weights`） | 全部 D2H 备份 | 纯参数 allocation 丢弃；混合/非参数 weights 池分配（如 quantization scale）、以及 `sleep_preserve_parameter_names` 命中的参数 D2H 备份 | 同 `level=2` |
| KV cache（tag=`kv_cache`） | 丢弃 | 丢弃 | 丢弃 |
| ACL graph workspace | 留在 NPU（不在 sleep 池内） | 留在 NPU | 清空 |
| ACL graph params | 留在 NPU | 留在 NPU | 清空 |
| HCCL 组 | 保留 | 保留 | 销毁 |
| Mooncake segment（host DRAM） | 保留 | 保留 | 保留 |
| Mooncake client 与心跳 | 保留 | 保留 | 保留 |

两处不在上表：

- `worker.py::sleep` 调 `global_te.unregister_buffer()` 注销该引擎的 Mooncake 传输**内存注册**。它不影响已存数据（数据在 pool 的 host DRAM 上），只让该引擎暂时不能作为 RDMA 的源或目标；`wake_up` 时 `reregister_buffer()` 恢复。
- sleep 池里没有 `"runtime"` / `"cudagraph"` 分配，所以这两类不占 host，也不占 NPU 池。ACL graph 的显存走 torch 的 graph pool，不经过 `CaMemAllocator`，`sleep` 碰不到它，这是 §6.2「图能复用」和「extra cleanup 才释放」的同一件事。

`cpu_backup_tensor` 在 `wake_up` 只回拷、不清空：`camem.py::wake_up` 只做 `create_and_map` + H2D，没有 `_release_cpu_backup`。释放只发生在两处——allocation 被 free（`_python_free_callback`），或某次 `_put_to_sleep(offload=False)`。而 `sleep` 对已经 asleep 的 ptr 走 policy-conflict 分支直接 `continue`，不会改判。所以 D2H 备份一旦建立就常驻 host，直到该 allocation 被释放。这一段是 sleeping 和 active 两个阶段都要算的 host 占用。

依据：`camem.py`、`sleep_mode_backend.py`、`sleep_mem_optimized.py`、`worker.py`；上游 `vllm/device_allocator/sleep_mode_backend.py::CuMemBackend.suspend`、`vllm/config/vllm.py::use_cumem_cudagraph_pool`。

## 2. 本机三形态

| 形态 | 并行 | 每 rank 权重 | 占卡 |
|---|---|---|---|
| P | TP8 | 1/8 | 8 |
| D | DP8，每 DP 副本 TP1 | 完整模型 | 8 |
| 混部 | DP2 × TP4 | 1/4 | 8 |

三个形态各自是独立部署/进程组：

- P TP8：8 个 rank；
- D DP8：8 个 DP rank；
- 混部 DP2TP4：2 个 DP 组 × 4 个 TP rank。

同一时间只有一个形态 active；另外两个进程还在，NPU 显存大部分已释放，但 ACL graph workspace/params 和 HCCL 组仍占一部分（见 §1.1、§6.2）。

```text
P 引擎       (sleep)  ─┐
D 引擎       (sleep)  ─┼─ 同一台机器的 8 张卡
混部引擎     (active) ─┘
```

源形态必须先 sleep，目标形态才能 wake，因为二者不能同时在这 8 张卡上持有完整权重。

## 3. 权重：同形态跨机 P2P

### 3.1 原则

目标形态只找另一台机器上的同形态实例：

- P TP8 ← 远端 P TP8；
- D DP8 ← 远端 D DP8；
- 混部 DP2TP4 ← 远端混部 DP2TP4。

同形态意味着同 TP/DP/layout，权重 shard 一一对应，不需要 reshard。

### 3.2 传输方式

P TP8 → P TP8：

- donor 8 个 rank，各持 1/8；
- 目标 8 个 rank，各从对应 donor rank 拉 1/8；
- rank-to-rank 并行加载。

D DP8 TP1 → D DP8 TP1：

- 每个 donor DP rank 有完整权重；
- 每个目标 DP rank 从对应 donor rank 拉完整权重。

混部 DP2TP4 → 混部 DP2TP4：

- 每个目标 TP rank 拉同 rank 的 1/4；
- DP 组内映射一致。

结果：

> 目标所有 rank 并行拉，一把加载完；不经过本地盘，不做跨形态 reshard。

### 3.3 Ascend 对应实现：Netloader

vLLM-Ascend 已经有同形态 HCCL P2P 权重加载：

- `3rdparty/vllm-ascend/vllm_ascend/model_loader/netloader/netloader.py::ModelNetLoaderElastic`
- `3rdparty/vllm-ascend/vllm_ascend/model_loader/netloader/load.py::elastic_load`（目标侧）
- `3rdparty/vllm-ascend/vllm_ascend/model_loader/netloader/executor/elastic_load.py::P2PLoad`（`recv` 侧）/ `::P2PSend`（donor 侧）
- `3rdparty/vllm-ascend/vllm_ascend/model_loader/netloader/interaction/elastic.py::ElasticServer`
- server 预加载模型；
- client 校验 `device_id` / `model_path` / `tp` / `pp` 四项一致（`ElasticServer.register_handler`），不一致回 `JOIN_NACK`；
- client 通过 HCCL 按相同 partition 直接接收权重；
- 不读本地盘。

这就是同形态 P2P 传输。
P TP8、D DP8、混部 DP2TP4 都可以按相同 rank 直接收。

两侧的生命周期不对称，这是本方案能成立的关键：

- **donor 侧不用改**：`ElasticServer` 在 `load_model` 里创建后起一个 daemon 线程跑 `accept()` 循环（`elastic.py::ElasticServer.elastic_client_handler`），实例保存为 `_target_elastic_server` 且从不关闭。整个进程存活期间都能被拉，所以「已在服务的同形态实例」天然可以当 donor。
- **目标侧有现成入口，但要加一种加载源**：level 2 回填走 `NPUWorker.reload_weights` → `model_runner.reload_weights`（引擎 RPC `collective_rpc("reload_weights", ...)`，e2e 用例 `test_sleep_level2_reload.py` 就是这条路）。上游 `inplace.reload_weights` 支持两种源：`weights_iterator`（内核格式，直接 `param.copy_`）和 `weights_path`（走 `get_model_loader(...).get_all_weights`，checkpoint 格式）。两种都不走 HCCL P2P。
- `P2PLoad.load(model)` 不返回 iterator，它直接 `recv` 到已有参数张量里（`_get_recv_transfer_items` + `receiver_pg.recv([tensor], ...)`），也就是内核格式就地填充。

当前差距只有两处：

- 在 `reload_weights` 里加第三种加载源：调 `P2PLoad.load(model)` 而不是从 iterator/path 取；
- 补 donor 选择：从哪台机器的哪个 rank 拉（`elastic_load` 的 `sources` 参数形状是 `[{device_id, sources:[...]}]`）。

不需要重新造传输，也不需要改 donor。

其他路径：

- `weight_transfer_config` 是 trainer → worker 的权重更新，不是 P/D 引擎之间的 donor 协议；
- `RFork` 是 seed 加载，sleep mode 下被 bypass。

结论：

> **Ascend 有同形态 P2P 权重加载，核心就是 Netloader；缺的是把它接到 level 2 wake，而不是缺传输。**

### 3.4 前提

- donor 和目标同模型、同 revision；
- 同 TP/DP/layout；
- donor 节点 alive，且不被 sleep；
- 目标先 `POST /wake_up?tags=weights`；
- 所有 rank 拉完并 barrier；
- 再 `POST /wake_up?tags=kv_cache`。

如果 donor 不可用，才降级。注意 level 2 不会在 host 保留完整权重：

- 默认从本地盘/3FS 加载，只做 fallback；
- 如果要 host 完整权重 + H2D，必须额外常驻一份 host 副本，这会抵消 level 2 省 host 的意义，需要单独算代价。

不要把本地盘当主路径，也不要把 host 副本当成 level 2 的免费 fallback。

## 4. KV：三个引擎连同一个本机 Mooncake 池

三个形态各带 Mooncake connector，但接的是**同一个本机 `mooncake_master`/逻辑池**：

- 同一个 master 地址、tenant/namespace；
- 同一个模型、revision、`block_size`；
- 同一个哈希算法与 `NONE_HASH` 种子：`CacheConfig.prefix_caching_hash_algo`（默认 `sha256`，可复现）+ `PYTHONHASHSEED`（`kv_cache_utils.py::init_none_hash` 用它派生 `NONE_HASH`）。不设 `PYTHONHASHSEED` 且用非加密哈希时，vLLM 会自己随机生成种子并 `warning_once`，此时 block hash 跨进程不可复现，池里的 key 对不上；
- 每个引擎有自己的 client/segment，不是共享同一段物理 DRAM；
- sleeping 引擎的 segment 留在进程内；master 侧的 client 存活判定靠 client 自己的心跳线程（`client_service.cpp::StorageHeartbeatThreadMain` 每 1s `Ping`，`DEFAULT_CLIENT_LIVE_TTL_SEC=10`），该线程在 `MountSegment` 时启动、不受 sleep 影响，所以 sleeping 实例不会被判死、segment 不会被当作离群清理。

### 4.1 三形态的 TP/DP 不同，池里的 key 为什么还对得上

`PoolKey` 的字段是 `model_name / head_or_tp_rank / dcp_rank / pp_rank / kv_cache_group_id / cache_role / cache_family / chunk_hash`（`metadata.py::KeyMetadata.to_string`）。三形态在这几个字段上的取值：

- 若模型是 MLA（`model_type` 落在 vLLM `is_deepseek_mla` 列表里，如 `deepseek_v3` / `deepseek_v32` / `glm4_moe_lite` / `kimi_k2` 等，见 `model_arch_config_convertor.py::is_deepseek_mla`），`pool_worker.py::_init_key_head_config` 把 `num_kv_head` 置为 1；
- 于是 `put_step = tp_size // 1 = tp_size`，`head_or_tp_rank = tp_rank // put_step = 0`——**TP8、TP4、TP1 全是 0**；
- `put_step` 只决定本 rank 负责写哪些 block（`kv_transfer.py::_tp_replicas` 按 `candidate_index % put_step` 分片），不进 key；
- DP rank 也不进 key。

所以 P TP8 / 混部 DP2TP4 / D DP8 TP1 写出的 key 完全一致，同一 hash 的块在池里只有一份完整内容，任何形态任何 rank 都能直读。

字节层面也对得上：MLA 的 latent KV（`kv_lora_rank + qk_rope_head_dim`）不做 TP 切分，`pool_worker.py::get_group_tp_size` 对 MLA 返回 `min(tp_size, 1) = 1`，即整块归单 rank，`_expand_lookup_keys_by_rank` 也只展开到 `head_or_tp_rank=0`。P 的 rank3 写进去的块，D 的 rank0 读出来是同一份字节，不需要重排。

这是本方案能选三种任意 TP 形态共池的前提。若模型不是 MLA，KV head 按 TP 切分，就要靠 `prefill_tp_size` / `decode_tp_size` 打开 TP mismatch 的子 key 拆分（`metadata.py::infer_tp_mismatch_info`），限制是非 MLA、非 hybrid layout、`num_kv_heads >= max(local_tp, peer_tp)` 且能整除；不满足就只能同 TP 形态之间共享。这条路径本方案不用，但需要写清楚前提是 MLA。

vLLM-Ascend 已有同类部署：

- [PD-Colocated with Mooncake Multi-Instance](https://github.com/vllm-project/vllm-ascend/blob/main/docs/source/tutorials/features/pd_colocated_mooncake_multi_instance.md)
- 两个 vLLM 实例共用同一个 `mooncake_master`；
- 都用 `MooncakeConnectorStoreV1`，`kv_role=kv_both`；
- 跨实例 KV 可复用。

本方案：

- 源形态在正常推理时就把完整 block 保存到 Mooncake；
- **decode 增量默认不保存**：`pool_scheduler.py` 在 `is_decoding and not save_decode_cache and not layerwise_offload` 时直接返回 `None`，不看 `kv_role`。所以 D 形态和混部形态必须显式设 `save_decode_cache=true`，否则池里只有 prefill 段；
- 不是请求结束才落盘，也不是按 token；
- sleep 前等最后一批 block 的保存完成；
- 目标形态 wake KV 后从同一个池读。

术语上不使用 SGLang HiCache 的 `write_through`：`AscendStoreConnector` 没有这个配置项。这里准确说法是 **block 完成后 save/put 到池**。

## 5. 切换流程

```text
1. 控制面选择目标形态
2. 源形态摘流，等在途请求结束
3. 等在途 step 完成；正常路径下最后一个 step 的 `wait_for_save` 会 join 保存队列（无 timeout，不能当容错屏障）
4. 走 sleep-safe drain（引擎/connector 小改），确认队列清空
5. 源形态 sleep，释放权重与 KV 显存（**必须 `reset_connector=false`**，否则池被清空；图与 HCCL 残留仍在，见 §6.3）
6. 目标形态 `POST /wake_up?tags=weights`
7. 目标 8 个 rank 从远端同形态 donor 做 Netloader/HCCL P2P
8. 所有 rank barrier
9. 目标形态 `POST /wake_up?tags=kv_cache`
10. 目标形态确认 Mooncake KV 可读
11. 路由切到目标形态
```

关键点：

- **必须显式传 `reset_connector=false`**。`EngineCore.sleep` 默认 `reset_connector=True`，会经 `pause_scheduler(clear_cache=True, reset_connector=True)` → `_reset_caches` → `reset_prefix_cache(reset_connector=True)` → `AscendStoreConnector.reset_cache` → `pool_scheduler.reset_store` → **`remove_all(force=True)` 把整个池清空**。这与「KV 留在池里给目标形态读」直接冲突。上游 docstring 写的是「只有 `wake_up` 前权重不变才设 False」——本方案正好是这种情况：权重从同模型同 revision 的 donor 回填，内容不变，KV 仍然有效。所以 `/sleep?level=2&reset_connector=false` 是本方案的硬前提，不是优化项。
- 反过来，默认值还可能让 sleep 失败：`KVPoolScheduler.reset_store` 在 `_in_flight_save_blocks` 仍有被跟踪的块时 `return False`，一路传到 `_reset_caches` 抛 `RuntimeError("Failed to reset the KV connector cache.")`。所以不传 `reset_connector=false` 时结果只有两种，清空池或直接失败，都不是我们要的。
- `reset_store` 的排空是 `kv_send_thread.request_queue.join()`（`pool_worker.py::reset_store`），**无 timeout**；它和我们自己加的 sleep-safe drain 是两回事，但同样说明「池操作在 sleep 前会阻塞」。
- `wait_for_save` 不是控制面 API；只能在 step 边界等它完成；
- `wait_for_save` 无 timeout；SDK 卡住会阻塞引擎，不能把它当可靠屏障；
- drain 的现成挂点有两层：`AscendStoreConnector.drain_queued_saves` 和 `NPUWorker._drain_store_send_queues`，后者唯一调用者是 `NPUWorker.disconnect_kv_transfer_peers`；
- `disconnect_kv_transfer_peers` 在生产路径没有调用者（只有 UT），`sleep()` 也完全不调 drain；
- 需要改引擎/connector：在 `NPUWorker.sleep` 或 sleep RPC 里，释放 NPU 前调用 connector 的 drain，**不要复用 disconnect**（disconnect 会连 `disconnect_all_peers`，把对端也断掉）；
- drain 失败必须 `raise`，不能继续 `unregister_buffer` / `suspend`；
- 这是一个小改动，不是阻塞方案：`drain_queued_saves` 已有超时和失败语义，只差 sleep 路径调用；
- 只有源形态 sleep 后，目标形态才有足够显存 wake（两份图残留常驻，见 §6.3）；
- 目标权重拉完前不能接流量；
- 源形态的 Mooncake connector/segment 在 sleep 期间保留；
- `wake_up` 只在 `tags is None or "kv_cache" in tags` 时 `reregister_buffer()`（`worker.py::wake_up`）。所以 `POST /wake_up?tags=weights` 之后、`POST /wake_up?tags=kv_cache` 之前，该引擎的 Mooncake 内存注册仍是注销状态，不能当 RDMA 源或目标。权重 P2P 走 HCCL 不受影响，但读池必须排在 `POST /wake_up?tags=kv_cache` 之后——这就是流程里 9 在 10 前的原因。

drain 失败/超时：切换失败，源形态不进入 sleep。
不承诺回切源形态——源保存链路已经可疑，不能把流量打回该实例；按故障恢复流程处理。

## 6. level 2、ACL 图与 HCCL

### 6.1 为什么 level 2

level 1 会把 weights offload 到 host。D DP8 每个 DP rank 持完整权重，所以 level 1 的 D 形态会在 host 放 **8 份完整权重**，不是一份；这是选 level 2 的主要量化理由。

level 2 走 `_discardable_parameters`：把模型**所有参数**的 storage 放进 discardable 集合，只扣掉 `sleep_preserve_parameter_names` 命中的（默认空）。`camem.py::discardable_allocations` 再用 `torch.npu.memory_snapshot()` 把它映射成 allocation 地址，条件是**该 allocation 的每个 block 要么 inactive、要么属于这些参数**——只要有非参数张量占着就整块不算。`sleep` 只丢弃这些 allocation，剩下的 tag=`weights` 分配（quantization scale 之类的非参数张量，以及混住参数的块）照常 D2H 备份。所以准确说法是“**纯参数 allocation 丢弃，混块与非参数 weights 池分配仍备份到 host**”。

注意：level 1 也会 discard KV；选 level 2 不是因为“KV 卸载需要 level 2”，而是因为**避免 D DP8 在 host 放 8 份完整权重**。

### 6.2 ACL 图和 HCCL

保留图的前提（资源去向见 §1.1）：

- 权重回填到原参数地址/布局；
- 模型结构或 TP/DP 布局不变；
- 否则必须重新 capture。

`level=2` 下权重是从 donor 按同 rank 拉到**原参数地址**，布局不变，所以 ACL 图可以直接复用，不需要重新 capture。这是选「同形态 donor」而不选「任意 P/D」的另一个收益。

### 6.3 三形态共存要算的显存账

sleeping 不等于把卡腾空。`CaMemAllocator` 只回收它自己池里的分配，ACL 图和 HCCL 的显存都不在池里，所以不打开 `sleep_mode_extra_cleanup` 就一直在。

设单卡容量 `C`，`W` 为某形态权重、`K` 为其 KV、`G` 为其图与通信残留。一个形态 active、另两个 sleeping 时需要：

```text
W_active + K_active + G_active + G_sleep1 + G_sleep2 ≤ C
```

权重和 KV 是互斥的，图与 HCCL 不是。所以三形态共存的门槛是 **两份图与通信残留的额外 headroom**，不是 `W_active + K_active ≤ C`。

两条路可选，按切换延迟取舍：

- 留图（默认）：切换快（不 re-capture），代价是每个 sleeping 形态都要预留 `G`；
- 打开 `sleep_mode_extra_cleanup`：sleeping 形态只留很小残留，但 wake 要重新 capture ACL 图、重建 HCCL 组。重 capture 只在 `tags is None or "kv_cache" in tags` 时做（`AclGraphSleepWakeupManager.wakeup`），即 `POST /wake_up?tags=weights` 不会重 capture，延迟代价落在第二步 wake 上。

`sleep_mode_extra_cleanup` 从 `additional_config.rl_config` 读（`get_ascend_config()`），是引擎级配置。三个形态是独立进程组，所以可以给每个形态单独设：切换频繁的留图，长期不用的设 `true` 把图和 HCCL 也放掉。

## 7. 成立条件

1. 三个形态同模型、同 revision；同形态 donor 同 TP/DP/layout。
2. 模型是 MLA（KV 不按 TP 切分），否则三形态跨 TP 共池需要另走 TP mismatch 子 key 路径，见 §4.1。
3. 三形态共用本机 8 卡、同一个 Mooncake master/逻辑池；同一时间一个 active，显存账满足 §6.3。
4. 源形态先 sleep，目标才能 wake。
5. 远端同形态 donor 保持 alive。
6. 三个本地进程不退出；否则进程内 Mooncake segment 消失。
7. 控制面负责摘流、sleep-safe drain、sleep/wake、权重 P2P、KV 恢复、路由切换。
8. `weight_nz_mode=0`。`NPUWorker.wake_up` 开头就检查这一项，非 0 直接 raise（`worker.py::wake_up`），理由是 NZ 布局在 RL/换权重场景会有精度问题。开 `rl_config.enabled=true` 会自动把 `weight_nz_mode` 覆写成 0（`ascend_config.py::RlConfig.apply`），同时顺手 `_disable_expandable_segments()` 并设 `VLLM_SERVER_DEV_MODE=1`——`/sleep`、`/wake_up`、`/is_sleeping` 路由只在 `envs.VLLM_SERVER_DEV_MODE` 为真时注册（`launchers/api_server/routers.py`）。所以「开 `rl_config.enabled`」一次解决三件事：NZ 关掉、allocator 的 expandable_segments 去掉、控制端点打开。这也正好匹配 Netloader 的 `transfer_processed_layout`（ND 路径）。

注意 `sleep_mode_extra_cleanup` 的判断是 `rl_config.enabled and rl_config.sleep_mode_extra_cleanup`（`worker.py::sleep`），所以 §6.3 里「打开 extra cleanup」也隐含要求 `rl_config.enabled=true`。

## 8. 不做的事

- 不做本机 engine→engine 权重 D2D：三形态不能同时占卡，源形态必须先 sleep；
- 不做任意 P/D 跨形态权重加载：`num_kv_head`/TP layout 不同，Netloader 的 `(device_id, model_path, tp, pp)` 校验也过不去；
- 不把本地盘作为权重主路径；
- 不把 `weight_transfer_config` 当成 P/D donor 协议；
- 不让 kvcm 实现引擎内部 sleep/wake；
- 不重新造 P2P 权重传输，复用 Netloader。

## 9. 探索通过后，kvcm 加什么

如果验证通过，kvcm 加的是**形态转换**，不是新的 KV 操作：

- D8 决定 P/D/混部角色下发给哪些引擎；
- D8 维护 active/sleeping 状态，触发 sleep/wake，和路由联动；
- KVT 增加 engine 角色状态；
- D9 记录切换审计、耗时、失败回切、KV 回填命中率；
- KV 复制/保留仍走现有 D2 操作。

边界：

- kvcm 只做“选角色、发切换、看结果”；
- 执行在引擎/编排层；
- 形态转换先由 vLLM-Ascend 侧验证，通过后再进 D8。

## 10. 验收

1. 同一台 8 卡机器上三形态可以逐个初始化并 sleep，只有一个 active。
2. 源形态 sleep 后，进程内 Mooncake connector/segment 仍在。
3. 源形态已保存的完整 block，目标 wake 后能命中；用 backend 的 `batch_is_exist` / `batch_get_key_info` 核验，不只靠请求成功。
4. level 2 + `sleep_mode_extra_cleanup=false` 下 ACL 图和 HCCL 组保留。
5. 目标从远端同形态 donor 通过 Netloader/HCCL P2P 加载权重，所有 rank 一把完成。
6. 同形态校验靠 `ElasticServer.register_handler`：比较 `device_id`（= 全局 rank）/ `model_path` / `tp` / `pp`，任一不符回 `JOIN_NACK`，`elastic_load` 返回 `None`，加载失败而不是静默错位。本方案三形态的 `(tp, pp)` 分别是 `(8,1)` / `(1,1)` / `(4,1)`，两两不同，所以这四项足以区分形态；DP 拓扑本身不在校验里，靠控制面按「同形态」选 donor。
7. sleeping 形态的参数 allocation 已丢弃；混合/非参数 weights 池分配仍占 host，ACL 图和 HCCL 组仍占 NPU。
8. sleep 前 drain 失败时，源形态不进入 sleep；路由不把流量打回该可疑源，按故障恢复处理。
9. 路由不会把请求发给 sleeping 形态。
