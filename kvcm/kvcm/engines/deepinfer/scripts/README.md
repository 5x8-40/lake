# DeepInfer 双池 Mooncake 部署与实测脚本

本目录提供 DeepInfer 纯 DRAM 双池（**block 池** + **SWA 池**）的独立启停脚本、容量预设模板、多节点 DRAM segment 扩容脚本，以及可在无 NPU Linux 或昇腾 A2 上运行的实测冒烟脚本。

核心约束（见 [DESIGN.md](../DESIGN.md)）：
- block 与 SWA 各用一套独立 `mooncake_master` + Store Service，端口、DRAM 配额、水位与租约完全隔离。
- 单副本、关闭 Master HA（`--enable_ha=false`）、关闭磁盘 offload（`--enable_offload=false`）。
- 推理 Worker 仅作为纯客户端接入（`MooncakeStorageBackend` 强制 `global_segment_size=0`），不向任一池贡献本机内存。
- 不依赖 kvcm daemon、Ledger 或 `KvOps` bridge。

## 端口规划（单机无冲突默认值）

| 池 | Master RPC | Master Admin / Metrics | 可选 HTTP Metadata (`--metadata-mode http`) | Store Service TE 端口 | Store Service HTTP (`--store-mode service`) | Worker 纯客户端 TE 端口 |
| --- | --- | --- | --- | --- | --- | --- |
| **block** | `50151` | `9103` | `8180` | `18101` | `8181` | `18111` |
| **swa** | `50251` | `9203` | `8280` | `18201` | `8281` | `18211` |

`start_dual_pool.sh` 启动前会自动校验两池全部端口互不冲突，启动后会通过 Master Admin `/get_all_segments` 核验每个 segment 确实挂载到了目标池且未误挂到对侧池。

## 容量预设

| 预设名 | 配置文件 | block DRAM | SWA DRAM | 典型用途 |
| --- | --- | --- | --- | --- |
| `smoke`（默认） | `presets/smoke.env` | `1 GiB` | `1 GiB` | 单机功能、隔离与淘汰冒烟 |
| `small-16g` | `presets/small_16g.env` | `16 GiB` | `2 GiB` | 小规模实测下限 |
| `small-64g` | `presets/small_64g.env` | `64 GiB` | `4 GiB` | 小规模实测上限 |

另提供 `presets/pool_store_service.json.tmpl` 供 `python -m mooncake.mooncake_store_service` 参考。

## 1. 无 NPU Linux 快速启停（TCP）

```bash
# 先做配置与隔离干跑校验（不要求安装 mooncake_master）
bash start_dual_pool.sh --preset smoke --protocol tcp --dry-run

# 启动双池（每池 1 GiB，P2PHANDSHAKE）
bash start_dual_pool.sh --preset smoke --protocol tcp

# 如需改用各池独立嵌入式 HTTP Metadata Server：
# bash start_dual_pool.sh --preset smoke --protocol tcp --metadata-mode http

# 核验两池健康与已挂载 segment
curl -fsS http://127.0.0.1:9103/get_all_segments
curl -fsS http://127.0.0.1:9203/get_all_segments

# 停止全部服务（先停 Store Service，再停 Master）
bash stop_dual_pool.sh
```

小规模实测（16 GiB / 2 GiB 或 64 GiB / 4 GiB）：

```bash
bash start_dual_pool.sh --preset small-16g --protocol tcp
# 或
bash start_dual_pool.sh --preset small-64g --protocol tcp
```

## 2. 昇腾 A2（AscendDirectTransport）启动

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

## 3. 多节点扩展：向指定池注册额外 DRAM Segment

单机 PoC 跑通后，可在任意新增存储节点上独立向 **block 池**或 **SWA 池**挂载额外 DRAM segment；推理 worker 的 key 规则、客户端代码以及另一侧池均无需变更。

例如，Master 运行在 `10.0.0.1`（block RPC `:50151`、Admin `:9103`），在存储节点 `10.0.0.2` 上为 block 池追加 32 GiB DRAM：

```bash
bash add_segment_node.sh \
  --pool block \
  --master 10.0.0.1:50151 \
  --admin-url http://10.0.0.1:9103 \
  --segment-bytes 34359738368 \
  --host-ip 10.0.0.2 \
  --te-port 18102 \
  --protocol tcp
```

在存储节点 `10.0.0.3` 上为 SWA 池追加 4 GiB DRAM（走 RDMA 时传 `--protocol rdma --device-name <hca>`）：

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

## 4. 双池读写 + 淘汰 + 断连降级实测脚本

`smoke_dual_pool.py` 会依次验证：
1. 双池并发 `put` / `exists` / `get_into` / `delete`、长度不符报错与跨池隔离；
2. SWA 池容量压测触发淘汰或 `MooncakePoolFullError`（同时确认 block 池哨兵数据完好）；
3. 单独杀掉 SWA Master：严格模式抛出可识别 `MooncakeConnectionError`/`MooncakeTimeoutError`，降级模式优雅降级且 block 池不受影响，重启 SWA Master 后 `reconnect()` 恢复；
4. 先关 SWA 客户端，确认 block 池继续服务后再全量收尾。

```bash
# 离线自检（CPU CI / 无 mooncake wheel 环境）
python3 smoke_dual_pool.py --self-test

# 无 NPU Linux 一键托管双池并跑完 4 个实测阶段
python3 smoke_dual_pool.py --manage-cluster --preset smoke --protocol tcp

# 昇腾 A2（使用空闲卡 6 作为 worker client，卡 4/5 作为两池 Store Service）
python3 smoke_dual_pool.py --manage-cluster --preset smoke --protocol ascend \
  --host-ip <本机非环回IP> --ascend-device 6 --hccl-port-range 26300-26334
```
