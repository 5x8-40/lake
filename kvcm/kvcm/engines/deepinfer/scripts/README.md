# DeepInfer 双池 Mooncake 部署与实测脚本

本目录提供 DeepInfer 双池（**主 KV / block 池** + **SWA 池**）的独立启停脚本、容量与介质预设模板、多节点 DRAM segment 扩容脚本，以及可在 RDMA/昇腾 A2/A5 或无 NPU Linux 上运行的实测冒烟与 Phase 3 评估脚本（8 卡 A5 实测结果与冷启动手册见 [EVAL_A5.md](../EVAL_A5.md)）。

核心约束（见 [DESIGN.md](../DESIGN.md)）：
- block 与 SWA 各用一套独立 `mooncake_master` + 存储介质（block 支持 **NoF SSD** 或 **DRAM**；SWA 保持 **DRAM**），端口、配额、水位与租约完全隔离。
- 单副本、关闭 Master HA（`--enable_ha=false`）、关闭文件级磁盘 offload（`--enable_offload=false`）。
- **目标数据面为 RDMA/DMA**（RoCE / InfiniBand：`--protocol rdma`；昇腾 A2/A5 HIXL：`--protocol ascend`）；`--protocol tcp` **仅作本地功能冒烟或无 RDMA 环境时的退化基线**，不代表生产吞吐。
- **Worker `global_segment_size >= 0`（默认 `0` 纯客户端）**：推荐保持 `0`，避免推理 worker 重启/退出时带走其他 worker 依赖的共享副本；若需让 worker 同时向目标池贡献本机 DRAM segment，允许配置任意正整数（仅拒绝 `< 0`），前提见下节说明。
- 不依赖 kvcm daemon、Ledger 或 `KvOps` bridge。

## 端口规划（单机无冲突默认值）

| 池 | Master RPC | Master Admin / Metrics | 可选嵌入式 HTTP Metadata (`--metadata-mode http`) | DRAM Store Service TE 端口 | Store Service HTTP (`--store-mode service`) | Worker 客户端 TE 端口 |
| --- | --- | --- | --- | --- | --- | --- |
| **block** | `50151` | `9103` | `8180` | `18101` | `8181` | `18111` |
| **swa** | `50251` | `9203` | `8280` | `18201` | `8281` | `18211` |

`start_dual_pool.sh` 启动前会自动校验两池全部端口与 metadata server URI 互不冲突；对 DRAM Store Service 启动后会通过 Master Admin `/get_all_segments` 核验每个 segment 确实挂载到了目标池且未误挂到对侧池。

## 容量与介质预设

| 预设名 | 配置文件 | block 介质与容量 | SWA 介质与容量 | 默认协议 | 典型用途 |
| --- | --- | --- | --- | --- | --- |
| `smoke`（默认） | `presets/smoke.env` | DRAM `1 GiB` (`replica_num=1`) | DRAM `1 GiB` (`replica_num=1`) | `tcp`（退化冒烟） | 单机功能、隔离与淘汰冒烟 |
| `small-16g` | `presets/small_16g.env` | DRAM `16 GiB` (`replica_num=1`) | DRAM `2 GiB` (`replica_num=1`) | `tcp`（可覆写 `rdma`/`ascend`） | 纯 DRAM 小规模实测下限 |
| `small-64g` | `presets/small_64g.env` | DRAM `64 GiB` (`replica_num=1`) | DRAM `4 GiB` (`replica_num=1`) | `tcp`（可覆写 `rdma`/`ascend`） | 纯 DRAM 小规模实测上限 |
| `block-nof-ssd` | `presets/block_nof_ssd.env` | **NoF SSD** (`BLOCK_SEGMENT_BYTES=0`, `replica_num=0, nof_replica_num=1`) | DRAM `2 GiB` (`replica_num=1`) | **`rdma`**（可覆写 `ascend`） | 主 KV 走 NoF SSD + SWA 走 DRAM 目标部署 |

另提供 `presets/pool_store_service.json.tmpl` 供 `python -m mooncake.mooncake_store_service` 参考。

## Worker `global_segment_size` 配置说明（`>= 0`）

`MooncakeClientOptions.global_segment_size` 与启动脚本的 `--block-worker-segment-bytes` / `--swa-worker-segment-bytes` 均接受任意 `>= 0` 的字节数（仅拒绝 `< 0`）：

- **默认 `0`（推荐，纯客户端）**：所有 DRAM 容量由独立 Store Service 进程持有，推理 worker 重启、扩缩容或 OOM 退出不会导致其他 worker 正在读取的共享 KV 副本失效。
- **配置正数（`> 0`，worker 兼挂本机 DRAM segment）**仅在同时满足以下前提时建议启用：
  1. 推理节点本机空闲 DRAM 富余，不会与模型权重、staging buffer 或引擎运行态内存竞争；
  2. 业务可以接受该 worker 退出/重启时其所挂载本机 segment 上的副本随之失效（按 miss 回算恢复）；
  3. 严格保持 block 与 SWA 两池各自独立的 `local_hostname`、Master 地址与 segment 配额，不混挂到同一 Master。

## 1. 主 KV 池 NoF SSD 模式（`block-nof-ssd`）

对齐 [DESIGN.md](../DESIGN.md)（block 走 NoF SSD、SWA 保持 DRAM）：

- **编译前提**：Mooncake Master 与 Client 需打开 `-DUSE_NOF=ON` 重新编译（上游 `CMakeLists.txt` 默认 `OFF`）。
- **Master 侧挂载**：block Master（Master A）通过 `MasterService::MountNoFSegment` 挂载远端 SPDK NVMe-oF Target，无需启动 block DRAM Store Service（`BLOCK_SEGMENT_BYTES=0`）。`start_dual_pool.sh` 会自动向 `block_master` 传递 NoF 淘汰与心跳参数：
  - `--nof_eviction_high_watermark_ratio=0.90`
  - `--nof_eviction_ratio=0.05`
  - `--nof_heartbeat_interval_sec=10`
  - `--nof_heartbeat_probe_timeout_ms=1000`
  - `--nof_heartbeat_failures_threshold=3`
- **客户端写入策略**：`MooncakeClientOptions(pool_name="block", storage_media="nof_ssd")` 默认将 `ReplicateConfig` 设为 `replica_num=0, nof_replica_num=1`（只写 `NOF_SSD` 副本，不分配 DRAM 副本）。若当前安装的 Mooncake SDK 的 `ReplicateConfig` 未编入 `nof_replica_num` 字段：
  - 默认严格抛 `MooncakeUnsupportedFeatureError`（明确提示需要 `-DUSE_NOF=ON` 构建）；
  - 如需在过渡环境受控降级回 DRAM 副本，可显式开启 `fallback_to_dram_if_nof_unsupported=True`（或 `smoke_dual_pool.py --block-nof-fallback-dram`）。
- **客户端 SPDK 环境准备**（参考上游 Mooncake `nvmf-ssd-deployment-guide.md`）：
  1. 预留 hugepages：`echo 512 | sudo tee /proc/sys/vm/nr_hugepages`（按并发与 `local_buffer_size` 调整）；
  2. 导出环境变量：`MC_STORE_REGISTER_SPDK=1`、`MC_NOF_WORKERS=4`、`MC_NOF_SUBMIT_CHUNK_BYTES=131072`、`MC_NOF_INFLIGHT_BYTES_LIMIT=33554432`、`MC_NOF_IOVA_MODE=va`。

干跑校验与启动示例（RDMA 数据面）：

```bash
# 干跑校验（查看 block_master 的 --nof_* 参数、mooncake_ssd_register 命令及 SWA DRAM Store 命令）
bash start_dual_pool.sh \
  --preset block-nof-ssd \
  --protocol rdma \
  --device-name mlx5_0 \
  --host-ip 10.0.0.10 \
  --block-nof-targets "ip:10.0.0.21 path:/home/spdk;ip:10.0.0.22 path:/home/spdk" \
  --dry-run

# 实际启动（block Master + 自动调用 mooncake.mooncake_ssd_register；SWA Master + 2 GiB DRAM Store）
bash start_dual_pool.sh \
  --preset block-nof-ssd \
  --protocol rdma \
  --device-name mlx5_0 \
  --host-ip 10.0.0.10 \
  --block-nof-targets "ip:10.0.0.21 path:/home/spdk;ip:10.0.0.22 path:/home/spdk"
```

也可以先不传 `--block-nof-targets`，待双 Master 启动后单独通过 `mooncake.mooncake_ssd_register`（底层调用 `MooncakeDistributedNoFRegister.real_register` → `MasterService::MountNoFSegment`）注册或扩容 SPDK 目标：

```bash
python3 -m mooncake.mooncake_ssd_register \
  --master_server_address 10.0.0.10:50151 \
  --spdk_list "ip:10.0.0.21 path:/home/spdk;ip:10.0.0.22 path:/home/spdk"
```

## 2. 集中式 Metadata Server（etcd / Redis / HTTP）隔离配置

Transfer Engine 支持 4 种元数据发现模式（`--metadata-mode`）：

- `p2p`（`P2PHANDSHAKE`）：无中心依赖，适合单机冒烟与轻量 PoC；
- `http`：默认由两个 `mooncake_master` 各自在独立端口（`:8180` / `:8280`）启用嵌入式 HTTP metadata server；若使用外部 HTTP metadata server，需分别指定 `--block-metadata-server` 与 `--swa-metadata-server`（支持 `MC_METADATA_HTTP_TOKEN` 鉴权）；
- `etcd` / `redis`：多节点 RDMA/NoF 生产环境推荐使用集中式元数据服务。**两池严禁共享同一个未隔离的 etcd/Redis endpoint 或同一库/命名空间**，否则两端 Transfer Engine 的 segment 元数据键会互相污染：
  - **etcd**：建议部署两套独立 etcd 实例或独立端点/端口（如 `etcd://10.0.0.5:2379` 与 `etcd://10.0.0.5:2389`），或在支持前缀隔离的部署中分属不同集群；
  - **Redis**：使用独立 Redis 实例，或通过不同逻辑库编号/端点隔离（例如 `redis://10.0.0.5:6379/0` 与 `redis://10.0.0.5:6379/1`）。

`start_dual_pool.sh` 会自动拒绝 `BLOCK_METADATA_SERVER == SWA_METADATA_SERVER`（`P2PHANDSHAKE` 除外）：

```bash
# 示例：使用独立 etcd 端点启动 block-nof-ssd + RDMA 双池
bash start_dual_pool.sh \
  --preset block-nof-ssd \
  --protocol rdma \
  --device-name mlx5_0 \
  --host-ip 10.0.0.10 \
  --metadata-mode etcd \
  --block-metadata-server "etcd://10.0.0.5:2379" \
  --swa-metadata-server "etcd://10.0.0.5:2389" \
  --dry-run
```

## 3. 无 NPU Linux 快速启停（纯 DRAM + TCP 退化基线）

```bash
# 先做配置与隔离干跑校验（不要求安装 mooncake_master）
bash start_dual_pool.sh --preset smoke --protocol tcp --dry-run

# 启动双池（每池 1 GiB DRAM，P2PHANDSHAKE，TCP 冒烟基线）
bash start_dual_pool.sh --preset smoke --protocol tcp

# 如需改用各池独立嵌入式 HTTP Metadata Server：
# bash start_dual_pool.sh --preset smoke --protocol tcp --metadata-mode http

# 核验两池健康与已挂载 segment
curl -fsS http://127.0.0.1:9103/get_all_segments
curl -fsS http://127.0.0.1:9203/get_all_segments

# 停止全部服务（先停 Store Service，再停 Master）
bash stop_dual_pool.sh
```

纯 DRAM 小规模实测（16 GiB / 2 GiB 或 64 GiB / 4 GiB；有 RDMA 网卡时建议加 `--protocol rdma --device-name <hca>`）：

```bash
bash start_dual_pool.sh --preset small-16g --protocol rdma --device-name mlx5_0 --host-ip 10.0.0.10
# 无 RDMA 时可退化为 tcp：
# bash start_dual_pool.sh --preset small-16g --protocol tcp
```

## 4. 昇腾 A2/A5（AscendDirectTransport / HIXL）启动

Ascend 版 Mooncake wheel（`mooncake-transfer-engine-npu`）要求：
1. `--host-ip` 必须为**非环回真实 IPv4**（`AdxlEngine` 拒绝 `localhost` / `127.0.0.1`）。
2. 同机多个进程必须分配互不重叠的 `ASCEND_RT_VISIBLE_DEVICES`、`ASCEND_BASE_PORT` 与 `HCCL_NPU_SOCKET_PORT_RANGE`（避免默认 16666 端口冲突）。
3. 如使用 RoCE，可先参考仓库已有 `kvcm/demo/cluster/env_ascend_a2.sh` 设置 `HCCL_IF_IP` / `HCCL_SOCKET_IFNAME` / `HCCL_INTRA_ROCE_ENABLE=1`。

```bash
export HOST_IP=<本机非环回IP>
export BLOCK_STORE_ASCEND_DEVICE=4
export SWA_STORE_ASCEND_DEVICE=5

bash start_dual_pool.sh --preset smoke --protocol ascend --host-ip "$HOST_IP"
```

## 5. 多节点扩展：向指定池注册额外 DRAM Segment

单机 PoC 跑通后，可在任意新增存储节点上独立向 **block 池**（DRAM 模式）或 **SWA 池**挂载额外 DRAM segment；推理 worker 的 key 规则、客户端代码以及另一侧池均无需变更。若 block 池处于 NoF SSD 模式，扩容请直接调用 `python3 -m mooncake.mooncake_ssd_register` 追加新的 SPDK NVMe-oF 目标。

例如，Master 运行在 `10.0.0.1`（block RPC `:50151`、Admin `:9103`），在存储节点 `10.0.0.2` 上为 block 池追加 32 GiB DRAM（RDMA）：

```bash
bash add_segment_node.sh \
  --pool block \
  --master 10.0.0.1:50151 \
  --admin-url http://10.0.0.1:9103 \
  --segment-bytes 34359738368 \
  --host-ip 10.0.0.2 \
  --te-port 18102 \
  --protocol rdma \
  --device-name mlx5_0
```

在存储节点 `10.0.0.3` 上为 SWA 池追加 4 GiB DRAM（如无 RDMA 可改 `--protocol tcp`）：

```bash
bash add_segment_node.sh \
  --pool swa \
  --master 10.0.0.1:50251 \
  --admin-url http://10.0.0.1:9203 \
  --segment-bytes 4294967296 \
  --host-ip 10.0.0.3 \
  --te-port 18202 \
  --protocol rdma \
  --device-name mlx5_0
```

下线新增节点（优雅卸载 segment）：

```bash
bash add_segment_node.sh --pool block --te-port 18102 --stop
```

## 6. 双池读写 + 淘汰 + 断连降级实测脚本

`smoke_dual_pool.py` 会依次验证：
1. 双池并发 `put` / `exists` / `get_into` / `delete`、长度不符报错与跨池隔离；
2. SWA 池容量压测触发淘汰或 `MooncakePoolFullError`（同时确认 block 池哨兵数据完好）；
3. 单独杀掉 SWA Master：严格模式抛出可识别 `MooncakeConnectionError`/`MooncakeTimeoutError`，降级模式优雅降级且 block 池不受影响，重启 SWA Master 后 `reconnect()` 恢复；
4. 先关 SWA 客户端，确认 block 池继续服务后再全量收尾。

```bash
# 离线自检（CPU CI / 无 mooncake wheel 环境）
python3 smoke_dual_pool.py --self-test

# 无 NPU Linux 一键托管纯 DRAM 双池并跑完 4 个实测阶段（TCP 冒烟基线）
python3 smoke_dual_pool.py --manage-cluster --preset smoke --protocol tcp

# 连接已启动的 RDMA + 主 KV NoF SSD 双池
python3 smoke_dual_pool.py --protocol rdma --device-name mlx5_0 --host-ip 10.0.0.10 \
  --block-media nof_ssd --block-master 10.0.0.10:50151 --swa-master 10.0.0.10:50251

# 昇腾 A2（使用空闲卡 6 作为 worker client，卡 4/5 作为两池 Store Service）
python3 smoke_dual_pool.py --manage-cluster --preset smoke --protocol ascend \
  --host-ip <本机非环回IP> --ascend-device 6 --hccl-port-range 26300-26334
```

## 7. 昇腾 A5 8 卡 Phase 3 一键评估与驱逐隔离脚本

`eval_a5_phase3.sh` 用于在 8 卡 Ascend 950DT 上一键复现 [EVAL_A5.md](../EVAL_A5.md) 的全部 Phase 3 验收项：
1. 清理残留 `serve.py` / `multiprocessing.spawn` 进程，重启双池 Mooncake 与 8 卡 `serve.py`（自动探测模型路径变量、在非 `set -eu` 环境下 `source` CANN `set_env.sh`、`PD_TRANSFER=off`、`sitecustomize.py` 零侵入挂载）；
2. 执行 4.5k / 10k / 16k × 3 轮流式 TTFT 与精确字段召回基准（DP0 / DP1 / DP2）；
3. 核验 `put_batch unavailable count == 0` 与 Block / SWA Master 双池指标完全隔离；
4. 初始化 NPU ACL 上下文 + OpenSSL 3 `RTLD_GLOBAL` 预加载后，以 4 MiB 注册缓冲区通过 `put_from` 向 Block 池灌入 >16 GiB，断言 Block Master `master_evicted_key_count > 0` 且 SWA Master `master_evicted_key_count == 0`、`master_key_count` 增量为 0。

```bash
# 干跑校验（不重启服务、不占 NPU）
HOST_IP=172.18.158.71 MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017 \
  bash eval_a5_phase3.sh --dry-run

# 真机执行（CANN 9.2/9.3 与驱动 HIXL ABI 对齐后改为 PROTOCOL=ascend）
HOST_IP=172.18.158.71 MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017 \
  DEEPINFER_DIR=/home/ma-user/AscendCloud/DeepInfer PRESET=small-16g PROTOCOL=tcp \
  bash eval_a5_phase3.sh
```
