# KVCM（KV Centric Manager）

KV 管理控制面：独立于推理引擎与 KV 池的第三进程。使命两条：**让 KV 到位**（预热/保活/降层/驻留）+ **告诉 Router KV 在哪**。Mooncake 为首个接入后端；能力按版本显式声明，后端可替换。**当前目标版本：Mooncake v0.3.13.post1**（master / client 同版本）。

## kvcm 分两个平面

像 Kubernetes 的 kube-controller-manager 和 kube-scheduler 是两个进程、但都属于 K8s 控制面体系——kvcm 也分两半，**归属同一体系，职责不同**：

| 平面 | 职责 | 状态 | 文档 |
|---|---|---|---|
| **控制面**（Control Plane） | **执行**：八项操作 copy / move / keepalive / pin / demote / promote / retain / remove、核验、记账、事件发布 | 已实现（copy 通，其余随能力接线） | [D1](design/D1-router-scheduling.md) / [D2](design/D2-kv-operations.md) / [D9](design/D9-kv-services.md) |
| **管理面**（Management Plane） | **决策**：请求选路、会话保留、KV 放置、扩缩容 | 共享池只读索引可独立运行，调度策略仍在设计 | [D8](design/D8-joint-scheduling.md) / [D8a](design/D8a-scheduling-algorithms.md) / [D8b](design/D8b-scheduling-sequences.md) / [D8c](design/D8c-shared-pool-index.md) |

**部署形态是另一层**，不影响归属：管理面可以独立进程、可以嵌入 Router、也可以和控制面同进程。控制面不做选路、不做扩缩、不持有前缀索引——那些是管理面的事。

**KV Fabric** 是这两个平面**合起来的终局形态**：应用发请求/会话，系统决定 KV 放置、复制、迁移、保留和计价。它不是第三个平面，也不是应用级 KV API——见 [D10](design/D10-kv-fabric-roadmap.md) §0。

## 文档导航

| 层 | 文档 | 内容 |
|----|------|------|
| **全局设计** | [design/D1-router-scheduling.md](design/D1-router-scheduling.md) | 控制面：Router 集成（选路面的外部接口） |
| | [design/D2-kv-operations.md](design/D2-kv-operations.md) | 控制面：KV 操作集（八项操作语义 + mooncake 机制事实） |
| | [design/D8-joint-scheduling.md](design/D8-joint-scheduling.md) | **管理面：统一调度中心（形态与边界）**：hook + KVT + L0/L1/L2 三环、收益量级、能力前提 |
| | [design/D8a-scheduling-algorithms.md](design/D8a-scheduling-algorithms.md) | **管理面：调度算法**：全部公式、推导、参数与收益模型（D8 的公式都在这） |
| | [design/D9-kv-services.md](design/D9-kv-services.md) | **控制面：执行与运营能力**：KV 对账 / 用量账本 / 容量建议 / 下线搬迁 / KV 保留与删除治理 / 回放（分支/跨区/rollout 归 D8，不重复） |
| | [design/D10-kv-fabric-roadmap.md](design/D10-kv-fabric-roadmap.md) | **愿景：KV Fabric 产品愿景**：价值金字塔、方向组合、三阶段、竞争定位与非目标 |
| | [design/code-architecture.md](design/code-architecture.md) | 服务化代码架构（五层；E10/E11/E15 设计依据） |
| **外部调研** | [../docs/research/kvcm-vs-oss.md](../docs/research/kvcm-vs-oss.md) | **调研：kvcm 与开源方案对比**：缺一个同时看得见请求、拿得到池权威的位置；三类信息、四个问题、backend-coupled、今天 vs KV Fabric；逐家符号级事实、上游图、我方短板 |
| **专项设计** | [design/kv-prefetch.md](design/kv-prefetch.md) | copy/prefetch 详细方案（A 壳请求 / B 显式副本复制权衡与时序） |
| | [design/D8b-scheduling-sequences.md](design/D8b-scheduling-sequences.md) | **管理面时序**：L0 选路 / L1 预取与保留 / L2 扩缩与下线的全部时序图 |
| | [design/D8c-shared-pool-index.md](design/D8c-shared-pool-index.md) | **管理面：共享池索引（评审稿）**：用链式块哈希和切片位图计算各实例的本机命中长度与预热差集 |
| **流程文档** | [design/flows/prefetch.md](design/flows/prefetch.md) | 预热流程步骤与数据流（每流程一篇，新增流程同目录另立） |
| **demo 记录** | [demo/](demo/README.md) | precopy 预热验证（**copy** 端到端，vllm-ascend + Mooncake 实测通过）；另有 soft pin 真机实验（[EXPERIMENTS.md](demo/EXPERIMENTS.md)） |
| **登记处** | [summary.md](summary.md) | 设计决策 D / 潜在问题 P / 工程项 E 全状态总表 |

## 启动共享池索引

在 `kvcm/` 下用 Python 3.12 运行。示例只监听本机，在没有 Master 和引擎时也能查空表。进程不加载 vLLM、Store 写客户端或任务账本。

```bash
python -m pip install -r requirements-index.txt
python -m kvcm.index_service --config scripts/index.example.json --port 8181
```

另开终端验证。下面为方便试用从 `/status` 取指纹；接入 Router 时应按双方约定的 `IndexLayout.layout_id` 校验配置。

```bash
url=http://127.0.0.1:8181
layout=$(curl -fsS "$url/status" | python -c 'import json,sys; print(json.load(sys.stdin)["layout_id"])')
curl -fsS "$url/query" -H 'Content-Type: application/json' -d \
  "{\"decision_id\":\"d1\",\"layout_id\":\"$layout\",\"candidates\":[{\"instance_id\":\"i0\",\"generation\":\"1\"}],\"token_ids\":[1,2,3,4]}"
```

- **查询。** [D8c §6.2](design/D8c-shared-pool-index.md) 的 `/query_by_hash` 用 `seq_hashes` 替换 `token_ids`，每块为 64 个小写十六进制字符。上限 2 MiB、1024 满块、64 个候选、`块数 × 候选数 × 切片数 ≤ 524288`。HTTP 400 参数错误、409 布局不符、413 超限、503 未就绪或视图失效；具体原因见 `error.code`。Router 自行选路；返回的 `remote` 不会发起复制。
- **只算长度。** 两个入口均可传 `"include_ranges": false`，池前缀中断后停止扫描，热键抽样只覆盖已扫描的块。此时 `ranges: []` 表示没有请求差集。要查缺片或触发下游预热，使用默认完整模式。
- **键格式。** [样例](scripts/index.example.json)按 vLLM / vLLM-Ascend 0.30.0 配置：模型名填路径最后一段，版本、块长、TP、`put_step` 与引擎一致。`sha256` 无附加键，引擎未设 `PYTHONHASHSEED` 时填 `"hash_seed": "vllm-none-hash"`，显式设为 `0` 时填 `"hash_seed": "0"`。`with_pcp` 默认 `false`，旧键含 `@pcp:0` 时填 `true`。两项都影响 `layout_id`。多插件镜像可用 `VLLM_PLUGINS=ascend python -m pytest tests/test_vllm_keys.py::test_upstream_parity -q` 核对上游模板。
- **信号源。** Mooncake v0.3.13.post1 需带 `libzmq` 和 `-DENABLE_KV_EVENTS=ON` 构建，运行时开启 KV 事件并保留 `object_key`，配置对应的 `master_pub`、`backend_id` 和只读 Admin 地址。`ready_pubs` 是 KVCM 补发端点映射，无补发时填 `{}`。
- **目录。** `slot` 稳定且唯一，`endpoints` 按切片顺序填 Admin 返回的 DRAM `transport_endpoint_`，其他已确认可复制的源段填 `external`。换实例更新 `generation` 和 `directory_epoch`，切主更新 `master_epoch` 及地址。替换配置后给两个进程分别发 `SIGHUP`，切空表重新定位；加载失败返回 503，修复后再次发信号。布局、容量和预算调整需重启。
- **预算与观察。** 各进程用同一配置、不同端口或主机。`limits` 的 keys/s、GET/s、bytes/s、在途数按全池填写，按 `replicas`（总进程数，1–8，默认 2）静态平分。8 进程时把样例的 `inflight` 至少调到 8。每次预扣编码请求行和响应体上限，成功后按实际体积返还。`sample_every` 每隔多少次非空查询异步抽查一次，0 关闭。`/live` 检查进程，`/ready` 表示能查询（含冷表），`/status` 看版本、记录数、事件断档、队列、丢弃与核验计数。只在受信内网开放接口。

```bash
# 两个真实 HTTP 副本 + 模拟 Master、Admin 和 READY 端点
python -m pip install -r requirements-dev.txt
python -m pytest tests/test_index_service.py -q
# Linux 单副本，8 候选、8 切片、每次 32 块；可加 --clients 8
python -m scripts.bench_index --entries 1000000 --requests 2000
# 256 块请求在命中 2 块后分叉，比较完整响应和只算长度
python -m scripts.bench_index --entries 50000 --blocks 256 --hit-blocks 2 --requests 350
```

基准按真实链式算法生成成对共享前半段的合成 token 请求，逐块轮换切片来源，填充后读取进程 RSS。固定抽取最多 32 对分支，各线程预热 50 次后，分别测内核、`/query_by_hash` 和 `/query` 长连接往返时间。`serial_p50_ms` 单独测串行 JSON 解码、输入准备与查询、响应编码；`kernel_only` 是用预计算摘要独立重放的内核时间，不参与加总。客户端与服务共用 Python 进程，不含事件流或在线 Admin 负载。用相同脚本对比旧版时，设置 `PYTHONPATH` 指向旧仓的 `kvcm/`，运行 `python scripts/bench_index.py --full-only` 并保持其余参数一致。

## 目录结构

```text
kvcm/
├── design/     # 生产化设计文档（控制面 D1/D2/D9 + 管理面 D8）
│   └── flows/  # kvcm 自己的流程（目前只有 prefetch；调度时序在 design/D8b-scheduling-sequences.md）
├── demo/       # precopy demo（copy）+ soft pin 真机记录；文档+代码+测试床自包含
├── kvcm/       # 服务代码（daemon、后端、流程、Ledger）
├── tests/      # 服务代码的 pytest
└── summary.md  # 登记处（D/P/E 编号总表）
```

`demo/` 保持自包含、可独立交付。服务代码在 `kvcm/kvcm/`。
