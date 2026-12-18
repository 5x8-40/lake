# KVCM 轨迹驱动仿真细节报告（方法、参数与全量实验结果）

本文档是 KVCM 轨迹驱动仿真的**唯一完整细节报告**，整合了仿真方法论、三条真实编程轨迹口径、全量参数与假设溯源表，以及汇报 PPT（`kvcm/report/KVCM-正式汇报-最终合集-20261201.pptx` 第 6–13 页、`kvcm/report/KVCM-汇报.pptx` 第 12–23 页）对应的全部实验数据表、消融对照与图表。

### 章节导航与汇报增益映射

| 章节 | 对应汇报维度 | 核心内容 |
|---|---|---|
| [§1 复现命令与实验总览](#1-复现命令与实验总览) | 工程可复现入口 | 五组仿真实验（6 节点保留、14 节点基线、PD 动态转换、局部性/压力网格、热点复制）与单测运行命令 |
| [§2 仿真方法、三条真实编程轨迹与参考实现](#2-仿真方法三条真实编程轨迹与参考实现) | 统一仿真底座 | 三条真实编程轨迹（原始规模 vs 混合到达率）、页级前缀键、HBM/DRAM 职责边界、Hook 三档、Decode KV 口径、参考实现与全局局限 |
| [§3 全量参数与假设溯源表](#3-全量参数与假设溯源表) | 统一硬件与模型设定 | DeepSeek-V4.1-Flash（BF16 3,200 B/token 主口径与 FP4 890 B 对照）、昇腾 A3 6/14 节点、TTFT 拟合及全部子实验参数溯源 |
| [§4 增益一：主动生命周期管理（6 节点主口径与缺口闭合分析）](#4-增益一主动生命周期管理6-节点主口径与缺口闭合分析) | 商业增益一（PPT P6–P7） | 6 节点 96 NPU 70% 锚点主口径（0.18–12 TB，seed 1/2/3）、理论命中上限与缺口闭合率、60% 敏感性与 k=16/32 切片对照 |
| [§5 增益二：PD 动态转换支撑（14 节点流体模型与切换代价消融）](#5-增益二pd-动态转换支撑14-节点流体模型与切换代价消融) | 商业增益二（PPT P8–P9） | E1 窗口流体模型（S0–S5）、6 档切换代价、S5 配比阶跃逐次过载分钟、滞后 vs 2σ 统计判据控制器、无池丢 KV 重算消融与 E4 快照 |
| [§6 增益三：数据局部性保障与网卡争用（DES E1–E5 与压力网格）](#6-增益三数据局部性保障与网卡争用des-e1e5-与压力网格) | 商业增益三（PPT P10–P11） | 近远端拓扑与网卡争用 E1–E5、负载×容量增益区间网格、单因素与最坏组合压力扫描、路由不计数据位置消融 |
| [§7 增益四：热点 KV 弹性复制（共享 128K 长文档热点集中扫描）](#7-增益四热点-kv-弹性复制共享-128k-长文档热点集中扫描) | 商业增益四（PPT P12–P13） | 热集合 0.5× 与 2× 集群 HBM、热节点数 1–14 扫描、TokenLake/Mooncake/KVCM 定向副本对比与净收益拐点 |
| [§8 附录：14 节点基线回放全量结果](#8-附录14-节点基线回放全量结果) | 14 节点基线对照 | 14 节点 224 NPU MRC、TTFT 与等效 NPU、停顿长度分桶复用损失、原样回传 vs 剥掉思维链下界、296 vs 360 GB HBM 敏感性 |

---

## 1. 复现命令与实验总览

```bash
# 依赖：numpy、matplotlib、pytest；Codex 编码需要 tiktoken
pip install numpy matplotlib tiktoken pytest

# 公开真实编程 trace 下载到 /tmp/traces（路径可用环境变量 CC256K / CODEX / QWEN_CODER 覆盖）
curl -L -o /tmp/traces/cc256k.jsonl https://huggingface.co/datasets/semianalysisai/cc-traces-weka-062126-256k/resolve/main/traces.jsonl
curl -L -o /tmp/traces/codex.json https://huggingface.co/datasets/Inferact/codex_swebenchpro_traces/resolve/main/codex_swebenchpro.json
curl -L -o /tmp/traces/qwen_coder.jsonl https://media.githubusercontent.com/media/alibaba-edu/qwen-bailian-usagetraces-anon/main/qwen_coder_blksz_16.jsonl

cd kvcm/sim

# (1) 单元测试（回放器语义、6 节点缺口闭合阈值、局部性流计数、PD 流体模型与统计控制器）
PYTHONPATH=. python3 -m pytest tests -q

# (2) 6 节点保留收益主口径（§4）
R="env KVCM_NODES=6 PYTHONPATH=. python3 -m kvcm_sim.run --util 0.7 --anchor lru --policies shared,kvcm-real,kvcm-oracle"
$R --trace cc256k --k 32 --out results/n6 --pool-tb 0.18,0.44,0.89,1.78,3.55,6 --seeds 1,2,3 --jobs 2   # codex / qwen_coder 同
$R --trace cc256k --k 32 --out results/n6 --pool-tb 9,12 --seeds 1,2,3 --jobs 2                         # 超标称大池收敛检查
$R --trace cc256k --k 16 --rate-k 32 --out results/n6 --pool-tb 0.44,1.78,6 --jobs 2                    # k=16 切片对照
env KVCM_NODES=6 PYTHONPATH=. python3 -m kvcm_sim.run --trace cc256k --util 0.6 --anchor lru \
    --policies shared,kvcm-real,kvcm-oracle --k 32 --out results/n6/u60 --pool-tb 0.18,0.44,0.89,1.78,3.55,6  # 60% 敏感性
PYTHONPATH=. python3 -m kvcm_sim.report_n6

# (3) 14 节点 PD 动态转换流体模型 + E4 切换代价（§5）
PYTHONPATH=. python3 -m pd.run

# (4) 14 节点池局部性 E1–E5、增益网格与压力敏感性（§6）
PYTHONPATH=. python3 -m kvcm_sim.locality_run --trace cc256k --jobs 2          # codex / qwen_coder / zipf 同
LOC_H=21600,7200 PYTHONPATH=. python3 -m kvcm_sim.locality_run --grid --trace cc256k --jobs 2
LOC_H=21600,7200 PYTHONPATH=. python3 -m kvcm_sim.locality_run --stress --trace cc256k --jobs 2

# (5) 热点复制增益场景扫描（§7）及局部性图表汇总生成
LOC_H=10800,3600 PYTHONPATH=. python3 -m kvcm_sim.hotspot --jobs 4 --sets 2
LOC_H=10800,3600 PYTHONPATH=. python3 -m kvcm_sim.hotspot --jobs 4 --sets 0.5 --hot 1
PYTHONPATH=. python3 -m kvcm_sim.locality_report

# (6) 14 节点基线回放（§8）
PYTHONPATH=. python3 -m kvcm_sim.run --trace cc256k --jobs 2                   # codex / qwen_coder 同
PYTHONPATH=. python3 -m kvcm_sim.report
```

---

## 2. 仿真方法、三条真实编程轨迹与参考实现

用公开 agentic trace 回放 KV 缓存的访问序列，不跑模型，比较三类策略在 **DeepSeek-V4.1（即 V4.1-Flash，公开规格；KV 按 BF16 存，3,200 B/token）+ 昇腾 A3（6 节点 96 NPU 主口径 / 14 节点 224 NPU 基线）+ HBM/DRAM 两层** 设定下的命中率（HBM 归推理引擎、纯 LRU、固定真实大小；KVCM 只管 DRAM 池；x 轴只扫池容量），再用 D8a §8.1/§8.2 的 TTFT 拟合换算成 TTFT 与等效 NPU 数。

### trace → 页级前缀键

| trace | 规模 | 时间线 | 哈希作用域 | 处理 |
|---|---|---|---|---|
| AgentX CC-256k（`semianalysisai/cc-traces-weka-062126-256k`） | 393 会话 / 68,266 请求 | trace 真实时间戳，服务时长用 `api_time` | 会话内 | main 链一条流、每个 subagent group 一条流、main 层一次性辅助请求各一条流 |
| Codex × SWE-bench Pro（`Inferact/codex_swebenchpro_traces`） | 610 trial / 20,230 调用 | **合成**：间隔 lognormal（P50 5.2 s / P90 23 s，按数据集 README） | 全局（内容） | tiktoken `o200k_base` 逐消息编码；第 k 次调用输入 = 第 k 条 gpt 消息前的全部消息 |
| Qwen-Bailian coder（`alibaba-edu/qwen-bailian-usagetraces-anon`） | 26,406 会话 / 43,011 请求 | trace 真实时间戳（2 h） | 全局 | `parent_chat_id` 链成会话 |

页 = 512 token；页键链式哈希 `key_i = hash(key_{i-1}, 页内 block ids)`，同一前缀在不同请求得到同一键。

**原始数据集规模 vs 仿真混合到达率口径区分**（切勿混用）：上表“规模”列为原始公开数据集精确请求/会话数（CC-256k 393 会话 / 68,266 请求；Codex 610 成功 trial / 20,230 次 LLM 调用，全集 731 trial 含失败未纳入，AgentX full 变体 135,282 请求未纳入；Qwen coder 26,406 会话 / 43,011 请求，真实采样跨度 7,198.9 s ≈ 2.0 h）。仿真回放将该会话集作为模板按 Poisson 到达有放回抽样放大（私有页加盐隔离），标定后的集群会话到达率见下表：

| 轨迹（对外称呼） | 原始数据集精确规模 | 14 节点基线到达率（会话/h） | 14 节点等效请求率（req/s） | 6 节点 70% 主口径到达率（会话/h） | 6 节点 60% 敏感性到达率（会话/h） |
|---|---|---:|---:|---:|---:|
| AgentX CC-256k（`cc256k`） | 393 会话 / 68,266 请求 | 10,871 | 383.1 | 5,123 | 4,571 |
| Codex × SWE-bench Pro（`codex`） | 610 trial / 20,230 调用 | 59,259 | 543.0 | 35,336 | 30,265 |
| Qwen-Bailian coder（`qwen_coder`） | 26,406 会话 / 43,011 请求 | 1,626,604 | 735.7 | 928,967 | 803,520 |

### 负载与规模

- 会话按 Poisson 到达，每次到达从 trace 均匀抽一个会话、按原时间线整段回放；副本之间私有页加盐隔离，跨会话共享页（Codex 的公共 system prompt、Qwen 的公共前缀）保留，副本不会制造 trace 里不存在的复用。
- 到达率按“理想命中下 prefill 占集群 NPU 时间 50%”校准（`results/calibration.json`）。
- 仿真 1/k 集群：14 个实例不变，每实例 HBM、池容量与总负载同除以 k，NPU 数再乘回 k；主结果 k=32。对照（CC-256k，标称池，abs 阈值固定 11，在 FP4 890 B/token 口径下测）：per-instance LRU 命中 k=32 为 95.81%、k=8 为 95.66%；shared-pool k=8 为 96.18%。路由失衡阈值不随 k 缩放（按 32/√k 缩放时 k=32 的 per-instance LRU 掉到 91.2%，是切片伪影）。
- 10 h 窗口，前 3 h 预热不计。

### 拓扑与策略

14 个实例（每实例 1 节点 16 NPU，PD 混部）。**HBM 归推理引擎**：每实例 296 GB 前缀缓存（vLLM `gpu_memory_utilization=0.85`，激活从预算里扣；敏感性 360 GB）、纯 LRU，所有策略相同，不随 x 轴变化；**KVCM 只管 DRAM 池**（`../design/D2-kv-operations.md`「操作图解」：八项操作只作用于池内副本，HBM 不在 kvcm 操作面）。DRAM 两种组织：

| 策略 | HBM（L0） | DRAM（L1） | 路由 |
|---|---|---|---|
| per-instance LRU | 引擎 LRU | 实例私有，write-through，LRU（总量同池） | cache-aware（看各实例 HBM+私有 DRAM 命中） |
| shared-pool LRU | 引擎 LRU | 全集群一个共享池（去重、任意实例可取），LRU | cache-aware（看各实例 HBM 命中；池对所有实例等价） |
| KVCM（主线） | 引擎 LRU（不碰） | 共享池 + 停顿期池保活 + 零引用优先 | 同上 |

- 路由：SGLang cache-aware 规则——失衡（max−min > abs 且 max > 1.5×min）走最短队列，否则走最长前缀命中。负载 = 在途请求数。
- 每个请求的整条前缀都被加载进服务实例 HBM，并写入/刷新 DRAM 层（读即续租，同 Mooncake lease）；触达按“叶先根后”，祖先页不比子孙页旧，各层驻留集合沿前缀闭合，命中长度用二分查找。
- 驱逐三类：`pinned`（保活，不可驱逐）> `lru1`（有活会话引用）> `lru0`（零引用，先驱逐）。基线所有页都在 `lru0`，即纯 LRU。
- **引用归会话**：CC trace 里约 40% 的已结束 subagent 页会被同会话后续流（其他 subagent）复用，按流计引用会把它们错杀；在途请求同样持有引用（同 vLLM `ref_cnt`）。
- 池保活只钉 ETA ≤ 2 × 池 LRU 驻留时间（在线估计：容量 / 新页写入速率）的停顿，钉预算池 50%（realistic 10%，见下）。

### hook 三档

| 档 | ETA | 会话结束 | 说明 |
|---|---|---|---|
| none | 无 | 无 | 池保活 / 零引用都不生效，KVCM 退化为 shared-pool + 全局视图 |
| realistic | 该流最近 5 次间隔的几何均值（上界 exp(μ+σ)）；冷启动用全局历史中位数 | 活跃窗 max(4×ETA上界, 300 s) 内没回来视为结束 | 只用历史，不用未来信息 |
| oracle | 真实间隔 | 知道是否还有下一轮 | 上界 |

realistic 的钉预算（10%）在 CC-256k、容量 1/8 标称上调过（更早一版模型，HBM 随 x 轴缩放）：预算越大越差（50% 时比 shared-pool 低 0.8 个点），因为按历史预测的停顿大多猜错，钉住的页挤掉了 LRU 本来留得住的内容。

### decode 写出的 KV

vLLM（生成 token 写满的块入 APC）与 SGLang（请求结束时整段插入 radix）都缓存 decode 写出的 KV。本仿真在请求结束时把“输入尾页 + 输出写满的页”写入服务实例 HBM 并写穿到 DRAM 层，h* 同样包含这些页。它们能否被下一轮命中，取决于下一轮输入是否原样携带本轮输出：

| trace | trace 暴露了什么 | 统计（同流相邻请求对） | 口径 |
|---|---|---|---|
| AgentX CC-256k | 输入 block hash + 输出 token 数 `out`（Anthropic 计数含 thinking），不分思维链/可见 | 80% 以本轮输入为前缀；其中 85% 输入增长 ≥ `out`；输出只占下一轮输入的 0.7% | 原样回传（影响很小） |
| Codex × SWE-bench Pro | 只有可见消息文本，reasoning 不在 trace 里；下一轮输入按构造原样包含上一条 gpt 消息 | 输出 = 上一条 gpt 消息的 token | 原样回传（可见部分精确） |
| Qwen-Bailian coder | 输入 block hash + `input_length` / `output_length`（`parent_chat_id` 链） | 99.6% 以本轮输入为前缀；99% 输入增长 ≥ `output_length`（中位增长/输出 = 1.12）；输出占下一轮输入的 13.4% | 原样回传（数据支持输出被完整带回） |

输出页的键取自同流下一请求输入里覆盖 `[本轮输入页数, (n_in + n_out) // 512)` 的页（要求下一请求以本轮全部输入页为前缀）。若下一轮实际剥掉了思维链，这些位置其实是可见回答 + 新内容，原样回传口径会高估——所以它是上界；“剥掉思维链”（输出全部不命中，即上一版口径）作为下界单独跑对照。

### 指标与换算

- 命中率 = 命中 token / 输入 token（token 加权，页粒度向下取整）；`h*` = 无限容量、全局共享时的命中率；lost reuse = 1 − h/h*。
- per-instance LRU 额外记录“集群任意层里有、但本实例看不见”的命中，用于把损失拆成“跨实例不可见”与“已被驱逐”。
- 按前一停顿长度（<10 s / 10–60 s / 1–10 min / 10–60 min / >1 h / 首轮）分组统计损失。
- TTFT（A3）= 2 × D8a §8.1 V4-Pro 拟合 TTFT（950，64 卡 · gbs=64；与 token 数相关的项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖的 KV 加载时间（共享池按跨节点 78 GB/s，敏感性 ROCE 23.8 GB/s；私有 DRAM 按本机 86 GB/s）。
- 等效 NPU = Σ(基线 NPU·s − 策略 NPU·s) / 墙钟秒（D8a §8.2），单请求 NPU·s = 2 × 拟合 TTFT（64 卡同时跑 64 个请求，单请求平均占 1 张 950 卡）。

### 参考实现（主线回放）

- **SGLang** `python/sglang/srt/mem_cache/radix_cache.py::evict`（按优先级弹叶子）与 `hiradix_cache.py::_evict_write_through`（L1→L2 write-through、降层不丢）——见 [`docs/research/sglang/block-lifecycle.md`](../../docs/research/sglang/block-lifecycle.md)。借鉴：叶先驱逐 + 前缀闭合（本回放用“叶先根后触达”的 LRU 等价实现），DRAM 层 inclusive write-through。差异：SGLang 的 L2 是实例私有，本仿真的 shared-pool / KVCM 把 DRAM 做成全集群一个池（lake 原则 4）。
- **vLLM** `vllm/v1/core/block_pool.py` 的 `ref_cnt` / `free_block_queue`（归 0 只进可驱逐候选，按逆序入队）——见 [`docs/research/vllm/block-lifecycle.md`](../../docs/research/vllm/block-lifecycle.md)。借鉴：在途请求持有引用；逆序释放保证尾块先被驱逐。差异：vLLM 引用只在单实例内、请求级；KVCM 的引用是会话级、跨实例的，覆盖停顿期。
- **Mooncake** `master_service.cpp::BatchEvict`（lease 硬过滤 → 无 soft pin 先逐 → soft pin 后逐）——见 [`../design/lease-pin-eviction.md`](../design/lease-pin-eviction.md)。借鉴：三类驱逐顺序（pinned > 有引用 > 零引用）就是 hard/lease、soft pin、普通 key 的分轮驱逐；读即续租对应本仿真“每次使用刷新 DRAM 层 LRU”。
- **SGLang cache-aware 路由**（失衡走最短队列、平衡走最长前缀）——见 [`docs/research/sglang/model-runner.md`](../../docs/research/sglang/model-runner.md)。直接沿用为所有策略共同的路由，区别只在路由能看到的缓存。
- **Tair KVCM Optimizer**（tair-kvcache `kv_cache_manager/optimizer`）：radix 前缀匹配 + 可插拔驱逐策略的纯 CPU 回放、`HitRate = HitTokens / InputTokens` 口径，本仿真沿用其口径与“无限容量理论命中”上限。差异：Optimizer 是单池、无路由、无会话停顿语义；本仿真多实例 + 路由 + 停顿期池保活，是为了量化 KVCM 的会话感知机制。
- **Evolving Infra**（arXiv 2611.12304）：lost KV reuse = 1 − h/h* 的定义与“LRU 驱逐仍在等工具调用的 KV”的损失归因思路，本仿真按停顿长度分组复现这类归因。

### 全局局限与口径演进说明（读结果前必看）

0. **上一版（commit 17c954d）模型有误**：HBM 与 DRAM 同比随 x 轴缩放，且 KVCM 的保活/预热会钉 HBM，越过了“HBM 归引擎”的职责边界，“其中 HBM”在策略间不同也来自这里。本版已改为 HBM 固定、引擎 LRU、各策略相同。更早两版还按 V4-Pro 布局假设 9,848 B/token，且下一轮从不命中上一轮输出；现改为官方 V4.1-Flash 结构、decode KV 入缓存；commit 5d63330 按官方 FP4 890 B/token 计，本版按用户决定改为 BF16 3,200 B/token。
1. **A3 数值与算力换算是假设**：HBM 预算按 vLLM `gpu_memory_utilization=0.85` 计（296 GB/实例，激活不扣时 360 GB 为敏感性；commit 91a7710 及以前按 100% HBM 的 450 GB）；V4.1 结构取自官方（V4.1 只公开了 Flash），KV 按 BF16 存（3,200 B/token；官方 FP4 口径 890 B/token 为对照）；A3 HBM/DRAM 可用量、实例切分、950→A3 与 V4-Pro→V4.1 算力换算均未核实（见 [§3 全量参数与假设溯源表](#3-全量参数与假设溯源表)）。命中率曲线只依赖“容量 / 负载”比和 bytes/token；TTFT 和 NPU 数还依赖算力换算。
2. **无排队**：TTFT 是同等每卡并发下的单请求时延，不含排队；命中率下降带来的排队放大没有算进去（真实收益偏保守还是偏乐观取决于工作点）。要 goodput / P95 排队需要 DES（参考文章 1.5）。
3. **CC trace 的 block hash 只在会话内有效**，跨会话共享（同一 Claude Code system prompt、同一 subagent 模板）不可见，shared-pool 的去重收益被低估。
4. **Codex 时间线是合成的**（trace 无时间戳），停顿与 hook 结果只能看作结构性的。
5. **输出命中按“原样回传”计**：主结果假设下一轮输入原样携带上一轮全部输出（含思维链）；trace 不区分思维链与可见输出，这是上界口径，“剥掉思维链”下界见 [§8 附录](#8-附录14-节点基线回放全量结果) 的对照表。
6. 页粒度 512 token、单次运行（seed=1）、无置信区间；切片 k=32（与 k=8 的对照见上）。
7. TTFT 拟合来自 950 单实例实测，不是 A3；跨节点传输按无竞争带宽计。
8. **池→HBM 预取不在范围内**：KVCM 向引擎发预取请求（`../design/kv-prefetch.md` 方案 A）未实现，未建模。


---

## 3. 全量参数与假设溯源表

每个参数标注来源；没有可核实来源的一律标 **假设**，等待用户校正。代码里的对应值在 [`kvcm_sim/params.py`](kvcm_sim/params.py)（硬件/模型/算力）与 [`kvcm_sim/replay.py`](kvcm_sim/replay.py) `Config`（策略/路由）。两处改动要同步本表。

### 1. 模型：DeepSeek-V4.1-Flash（公开规格）

DeepSeek V4.1 目前公开的只有 **DeepSeek-V4.1-Flash**（Hugging Face `deepseek-ai/DeepSeek-V4.1-Flash`，2026-09-10 发布，含 `config.json`、`inference/model.py` 与 `DeepSeek_V41_Tech_Report.pdf`）；没有 V4.1 Pro。下表按它取值。

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| 规模 | 552B backbone（另有 Engram 196B）；prefill 激活 8B、decode 激活 16B；40 层（20 层 causal encoder + 20 层 decoder，CED）+ 3 层 MTP | HF README「Introduction」+ 技术报告摘要 |
| 全局 KV 结构 | CSA2：只有 `kv_source_layer_ids = [2, 8, 14, 20]` 4 层存 main KV 与 indexer K，其余层 Reindex/Reuse 共享；这 4 层 `compress_ratios` = 2, 2, 2, 1 | `config.json` `text_config`；`inference/model.py` `Compressor` / `Indexer`（`owns_k = layer_id in kv_source_layers`） |
| 每 entry 字节（**主口径 BF16**） | main KV 512 维 × 2 B = 1,024 B；indexer K 128 维 × 2 B = 256 B；合计 1,280 B | 用户决定（2026-11-25）按 BF16 存 KV；维度取自 `config.json` `text_config`（`head_dim` 512、`index_head_dim` 128）；结构同下行 FP4，只换存储精度 |
| 每 entry 字节（官方 FP4，对照） | main KV 512 维 FP4（E2M1）+ 每 16 维一个 E4M3 scale = 288 B；indexer K 128 维 FP4 + 每 32 维一个 scale = 68 B；合计 356 B | `inference/model.py`（main latent `fp4_act_quant(latent, 16, …, float8_e4m3fn)`，indexer `fp4_act_quant(k, fp4_block_size=32)`）；README「FP4 main KV caching (E2M1, one E4M3 scale per 16 channels)」 |
| **全局 KV bytes/token（主口径）** | **3,200 B**（BF16：3 × 1,280 / 2 + 1,280） | 由上面几行推导；**主结果按此计** |
| 同上（官方 FP4，对照） | 890 B（= 3 × 356 / 2 + 356） | 与 README / 技术报告给出的 “890 bytes per token” 一致；commit 5d63330 的结果按此口径，未进本版主结果 |
| SWA KV | 每层 128 token 窗口，**不入持久 KV**，放在每机 10% DRAM 的短 TTL 池；缺失时 Encoder SWA Bounded Replay 只重算最后 `n_win` 个 token | 技术报告 §3.2.1–§3.2.2；**仿真忽略**（与前缀命中无关，重算 128 token 的开销在回放精度以内） |
| 权重 | 510 GB | HF safetensors 48 个分片合计（FP8 主体 + FP4 专家 + Engram 表；按全部放 HBM 计，偏保守） |

### 2. 硬件：华为昇腾 A3 集群

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| 规模 | 14 节点 × 16 NPU = 224 NPU | 用户给定（2026-11-24） |
| HBM / NPU | 64 GB | **假设**：910C 每芯片 128 GB、2 die，按 die 计 NPU（16 NPU/节点 = 8 芯片） |
| 实例切分 | 1 节点 / 实例（16 NPU），共 14 个实例；PD 混部 | **假设**：510 GB 权重单节点（1 TB HBM）放得下，按最小可放切分 |
| 激活 / workspace 预留 | 4 GB / NPU | **假设** |
| 引擎显存预算 | vLLM `gpu_memory_utilization = 0.85`：引擎只用每 die 64 × 0.85 = 54.4 GB，权重与激活/workspace 都从这 54.4 GB 里出 | 用户批准（2026-11-25）；vLLM 默认 0.9，取 0.85 留余量 |
| HBM KV / 实例（**主结果**） | **296 GB**：每 die 54.4 − 31.9 权重 − 4 激活 = 18.5 GB，× 16 = 296 GB；每实例 ≈ 9,250 万 token，全集群 4.1 TB ≈ 13 亿 token（BF16） | 由上面几项推导 |
| HBM KV / 实例（敏感性） | 360 GB：激活不从 0.85 预算里扣（每 die 54.4 − 31.9 = 22.5 GB） | 推导；[§8 附录](#8-附录14-节点基线回放全量结果)「HBM 预算敏感性」表 |
| （上一版） | 450 GB = 16 × (64 − 31.9 − 4)，按 100% HBM 计 | commit 91a7710 及以前，已弃用 |
| DRAM KV / 节点 | **1 TB**；全集群池 14 TB ≈ 43.8 亿 token（BF16） | **假设**（Atlas 800T A3 主机内存配置与 KV 可用比例待确认） |
| 本机 DRAM→HBM 带宽 | 86 GB/s | `kvcm/design/D8a-scheduling-algorithms.md` §9.1 A3 910C FabricMem 机内 rH2D（AICPU 展开）下限 |
| 跨节点池→HBM 带宽 | 78 GB/s；敏感性 23.8 GB/s | 同上 §9.1：FabricMem 跨机 rH2D 下限；ROCE rH2D |
| 存储层 | 只有 HBM + DRAM，无 SSD | 用户给定 |

### 3. Prefill 算力与 TTFT

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| TTFT 拟合式 | `TTFT = c + (1−hit)(a·N + b·N²)`，N 为 K-token；V4-Pro：c=0.0259，a=0.1856，b=0.0003338 | `kvcm/design/D8a-scheduling-algorithms.md` §8.1（**设备 A = 950**，不是 A3） |
| 拟合测点拓扑 | 64 卡 · gbs=64 | `tools/cmx-sim/measured.js`（设备 A，`deepseek-v4-pro`） |
| 单请求算力占用 | TTFT × 64 卡 / 64 并发 = 1 张 950 卡 × TTFT | 由测点拓扑推导（`noCacheTPS = N/TTFT` 与表内一致，说明 TTFT 是单请求口径） |
| 950 → A3 换算 | 1 张 950 ≈ **2 个 A3 NPU**（die）的 prefill 吞吐 | **假设**（待 A3 实测或厂商数据） |
| V4-Pro → V4.1-Flash 换算 | 拟合式中与 token 数相关的 a、b 项 × 8/49（prefill 激活参数比），固定开销 c 不变 | **假设**（拟合只有 V4-Pro；激活参数取自 V4.1 README 表 “# Activated Params 8B / 16B” 与 V4-Pro 49B） |
| A3 TTFT | `2 × TTFT_fit(V4.1 缩放后)`（同等每卡并发）+ 未掩盖的 KV 加载时间 | D8a §3.2 “掩不住”式；换算系数为 **假设** |
| 等效 NPU 数 | `Σ_请求 (NPU·s_基线 − NPU·s_KVCM) / 墙钟秒` | D8a §8.2 |
| 排队 | 不建模（无 DES） | 局限，见 §2 |

### 4. 负载

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| 会话到达 | Poisson；每次到达从 trace 里均匀抽一个会话、整段按原时间线回放；副本间私有页加盐隔离 | 方法设定 |
| 负载锚点 | 选到达率使**理想命中（无限容量、全局共享）下** prefill 占集群 NPU 时间 50% | **假设**（剩余给 decode；与策略无关的锚点） |
| 到达率（全规模） | CC-256k ≈10,871 会话/h；Codex ≈59,259 会话/h；Qwen coder ≈1,626,604 会话/h | 由锚点校准（V4.1 prefill 更便宜，约为上一版的 6.3 倍） |
| 仿真窗口 | 10 h，前 3 h 预热不计 | 方法设定 |
| 规模切片 | 仿真 1/k 集群（每实例 HBM、池容量与负载同比缩小，14 个实例不变），NPU 数再乘 k；主结果 k=32 | 方法设定；与 k=8 对照见 §2 |
| decode 写出的 KV | **入缓存**：请求结束时，引擎把输入尾页 + 输出写满的页写入本实例 HBM 并写穿到 DRAM 层；理想上限 h* 同样包含 | 对标 vLLM（满块生成 token 入 APC）与 SGLang（请求结束时整段插 radix）；方法设定 |
| 下一轮是否命中输出 | **主结果 = 原样回传**：下一轮输入以本轮输入为前缀、且原样携带本轮全部输出（含思维链）时，输出对应的页记为命中；**下界 = 剥掉思维链**：decode KV 从思维链起与下一轮输入分叉，输出全部不命中（上一版口径） | trace 只给输出 token 数（CC `out`、Qwen `output_length`）或可见文本（Codex），不分思维链/可见；按 trace 统计选主口径，见 §2「decode 写出的 KV」 |
| 页粒度 | 512 token | **假设**（CPU 开销折中；vLLM V4 block = 256 源 token） |
| Codex 调用间隔 | lognormal，P50 5.2 s、P90 23.0 s | `Inferact/codex_swebenchpro_traces` README §5（trace 本身无时间戳，时间线为**合成**） |
| Codex / Qwen 服务时长 | 2 s + output / 40 tok/s | **假设**（trace 无服务时长；CC 用 trace 自带 `api_time`） |

### 5. 路由与策略

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| 路由规则 | 负载失衡（max−min > abs 且 max > 1.5×min）走最短队列，否则走最长前缀命中 | SGLang cache-aware 路由规则（`docs/research/sglang/model-runner.md`）；阈值为 **假设** |
| abs 阈值 | 11 个在途请求，**不随切片缩放** | **假设**；CC 的 subagent 扇出让单会话瞬时并发与切片无关，按 32/√k 缩到 k=32 的 6 时 per-instance LRU 命中被压低 4.5 个点（91.2% vs k=8 的 95.7%），取 11 时 k=32 与 k=8 相差 < 0.2 个点 |
| HBM 归属 | 推理引擎：每实例前缀缓存，纯 LRU，**所有策略相同**，固定 296 GB/实例（敏感性 360 GB），不随 x 轴变化 | 用户校正（2026-11-25）；`kvcm/design/D2-kv-operations.md`「操作图解」节：“八项操作都作用于池内副本；HBM 工作集由引擎自己的读写路径加载，不在 kvcm 操作面” |
| x 轴 | 只扫 DRAM 池容量：标称 14 TB × {1/32 … 2}，另加 1× 与 2× 集群 HBM（4.1 / 8.3 TB）两点 | 方法设定 |
| 收益工作区间 | 池 ≈ 1–2× 集群 HBM（4.1–8.3 TB），MRC 图黄色带 | 用户定义（2026-11-25），替代固定 1/8 标称 |
| 重点池容量 | 标称 14 TB 与 1/4 标称 3.5 TB（TTFT / 消融 / 剥掉思维链 / HBM 敏感性） | 方法设定 |
| 基线 1：per-instance LRU | 引擎 HBM LRU + 实例私有 DRAM（write-through，总量同池），LRU | 对标 vLLM APC + 本地 offload（`docs/research/vllm/block-lifecycle.md`） |
| 基线 2：shared-pool LRU | 引擎 HBM LRU + 全集群共享 DRAM 池（去重、任意实例可取），LRU | 对标 Mooncake/LMCache 共享池（被动 LRU） |
| KVCM 池保活 | 停顿期把前缀钉在共享池（ETA ≤ 2 h，且 ≤ 2×池 LRU 驻留时间）；钉预算池 50%（realistic 10%） | **假设**（D8a §5 保留 TTL = ETA + slack） |
| 钉住时长 | oracle：到下一轮到达；realistic：`2 × ETA上界 + 5 s` | **假设** |
| KVCM 零引用优先（池） | 活会话（会话级引用，含在途请求）的池页后驱逐；realistic 活跃窗 = max(4 × ETA上界, 300 s) | lake 原则 4 “引用数>0 冻结”；窗口为 **假设** |
| hook：none | 无停顿信息，池保活/零引用都不生效 | 方法设定 |
| hook：realistic | 只用该流历史间隔：点估计 = 最近 5 次间隔的几何均值，上界 = exp(μ+σ)；冷启动用全局历史中位数 | 方法设定 |
| hook：oracle | 真实间隔，且知道会话/流是否还有下一轮 | 上界 |

### PD 转换（`pd/pd_params.py`）

模型、硬件与 prefill 代价沿用上面各节；PD 实验新增：

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| KV bytes/token | 3,200 B（BF16） | 用户给定（2026-11-25） |
| HBM KV / 节点 | 296 GB（gpu_memory_utilization 0.85 → 18.5 GB/die × 16）；敏感性 360 GB | 用户给定 |
| host 权重副本 | 510 GB/节点，只在 sleep/wake 档从 DRAM 池扣（池 14 TB → 0.49×） | 用户给定；prefill 乘数按 PR #90 MRC（KVCM 现实 hook）插值 |
| decode 每步耗时 t_step | 25 ms（满 KV 的 D 节点）；敏感性 12.5 / 37.5 ms | **假设**（roofline 估算 + 固定开销，A3 无实测） |
| TPOT SLO | 50 ms | `docs/features/slo.md` ITL P50（draft） |
| D 节点 KV 填充上限 | 90% | **假设** |
| P 节点利用率上限 ρ_P | 80% | **假设**（D8a §6.1 ρ_target） |
| 混部节点 prefill 占比上限 | min(ρ_P, 1 − t_step/TPOT_SLO) = 50% | 由上推导 |
| 窗口 | 300 s | 方法设定 |
| goodput 容忍 | 过载窗口 ≤ 1% | 方法设定 |
| P 节点排空 | 2 s | **假设**（≈ TTFT P95 量级） |
| sleep/wake 权重回填 + 唤醒 | 30 s；敏感性 10 / 120 / 600 s | **假设**（PR #89 未实测） |
| 池刷尾页带宽 | 54 GB/s/NPU（FabricMem D2rH） | D8a §9.1 |
| 池重读带宽 | 78 GB/s/NPU | D8a §9.1 |
| 无池点对点迁移带宽 | 23.8 GB/s/NPU（RoCE） | D8a §9.1；16 NPU 线性叠加为**假设**（乐观） |
| 写穿粒度 | 512 token/页（写满才入池） | 与 PR #90 页粒度一致；**假设** |
| 参考负载 | 平均约 12 个节点需求；goodput 以其倍数 α 报告 | 方法设定 |
| 注入场景 | 24h 正弦：总量峰谷 2:1；CC 需求占比 50% ± 40%（强）/ ± 15%（弱）；2h 周期快变 | **注入**，非数据集 |
| 丢 KV 重算档 | 切换 2 s；每切一个节点重算 = E4 杀掉重算满载值（CC 约 6,390 / Qwen 约 5,650 NPU·s）× 切换时刻 D 侧 KV 占用比例，摊 5 分钟进 prefill；P→D 同量 | E4 推导；摊入时长与 P→D 同量为**假设** |
| 统计判据控制器 | 规划窗口 300 / 600 s（翻滚），切片 60 s，合格条件 ḡ > 2σ/√m，切换后 120 s 内或切换未完成时跳过 | Evolving Infra §5.2 / 附录 E.3（论文默认 600 s、m=10） |
| S5 配比阶跃 | P 占比目标 0.5 ↔ 0.8，阶跃于测量段 2/6/10/14/18/22 h，斜坡 5 分钟；Qwen 到达率按 CC 实际需求补齐，总需求≈12 节点；逐阶跃统计负载 α* = 0.95 × 理想动态 P:D goodput | **注入**，非数据集 |

### 6. 池局部性扩展（`kvcm_sim/locality.py`，结果见 [§6](#6-增益三数据局部性保障与网卡争用des-e1e5-与压力网格)）

对应 Project 文档《KVCM 池化的近远端、冷热与争用》§4 的三项最小扩展与五组对照。

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| FabricMem 带宽 | 本机 86 GB/s、跨机 78 GB/s（rH2D，AICPU 展开下限；跨机上限 107） | `kvcm/design/D8a-scheduling-algorithms.md` §9.1 A3 910C |
| RoCE 带宽 | 本机 H2D 47 GB/s、跨机 23.8 GB/s | 同上 §8.1「跨机/本机怎么加」与 §9.1 |
| 池块所在节点 | `hash`：按页键哈希条带到 14 节点（扁平池默认）；`local`：写到写入请求所在节点 | `hash` 对标 Mooncake 默认分配；`local` 对标 Mooncake `ReplicateConfig::prefer_alloc_in_same_node` |
| 成本模型 | `flat`：一律跨机带宽、无争用（= 主线口径）；`topo`：分本机/跨机；`contend`：再按 `B/(1+在途流数)` 共享，跨机流同时占源节点出口与读者节点入口（多源并行读总量受入口约束），本机流占本机拷贝引擎 | NetKV（arXiv 2606.03910）`B_eff = B·(1−c)/(1+n_inflight)`，取 c=0 |
| 计入 TTFT 的读时间 | `max(0, τ − W)`；不重叠：读在 prefill 拿到算力后开始（W 不掩盖）；重叠：读从到达开始 | Evolving Infra 附录 E.3 `max(0, τ(x)−W)`；不重叠对应 SGLang HiCache / vLLM connector 的默认加载时机 |
| prefill 排队 | 每实例 16 个槽（1 NPU/请求），槽占用 = A3 计算时长 + 未掩盖读时间 | 方法设定；与主线“单请求 NPU·s = 2 × 拟合 TTFT”一致 |
| 切片口径 | 1/32 切片下计算时长 ×32、每节点带宽 ÷32；在途流数与槽占用按 Little 定律与全规模一致，时间量最后 ÷32 | 方法设定（**近似**：会话内间隔不放大） |
| 副本 | 副本作为独立条目占池容量、参与池 LRU；主副本被驱逐时连带删除 | Evolving Infra “拉取留副本挤掉 agent 的 KV”；D8a §6.5 Cost 项 |
| 被动副本 | 跨机读后读者节点留一份 | Mooncake 论文（持有者过载时转发 + 拉取留存） |
| 热点复制 | 热度 = 池读 EWMA（半衰期 300 仿真秒）；目标副本数 `r = ceil(λ_p × τ_req / ρ)`，ρ=0.5；`hot` 复制到出口最闲的节点（额外搬运计入源出口），`kvcm` 只在路由目标留存刚拉到的字节 | D8a §6.5 `r_target = ceil(λ_p/(μ_p ρ))`；`hot` 对标 TokenLake 热段复制 + 两选一 |
| 读副本选择 | 本机有就读本机；否则在持有者里两选一（出口在途流少者） | TokenLake power-of-two |
| 预测 TTFT 路由 | `argmin_i W_i + 未掩盖读_i + 计算_i` | Mooncake Conductor；Evolving Infra 附录 E.3 |
| 合成倾斜负载 | 共享长文档 32K token，全规模 80,000 篇（切片 2,500 篇；≈ 2× 集群 HBM、0.6× 池），文档按 Zipf(α) 选，α ∈ {0.6, 0.8, 1.0, 1.2, 1.4}；每会话 1–4 轮，每轮 +2 页问题 +1 页输出，间隔 lognormal 中位 20 s；到达率同样按理想命中下 prefill 50% 校准 | **假设**（cache-aware 路由会把文档分摊到各实例 HBM，所以文档总量要 > 集群 HBM、< 池，热文档才会落到池里被并发读）|

### 7. 压力敏感性与 KVCM 增益区间（`locality_run.py --stress / --grid`，全部【注入】）

| 参数 | 取值 | 来源 / 标签 |
|---|---|---|
| 回放窗口 | 6 h，前 2 h 预热（主线与 §6 为 10 h / 3 h）；切片仍为 1/32 | 截止时间约束下的缩短，**近似**；标称点 CC 命中 95.72%（10 h 窗口为 95.52%）。试过 1/64 切片：命中一致，但 CC 的 subagent 突发不随切片缩小，TTFT P95 被放大约 4×，弃用 |
| 链路模型 | `queue`：每节点出口 / 入口 / 本机 H2D 各一条 FCFS 链路（记空闲时刻），读时长含链路排队 | §6 的 `contend`（流开始时定速率）在接近饱和时总吞吐会超过链路容量，压力下不可用；低负载时两者一致 |
| 传输 | RoCE（本机 47、跨机 23.8 GB/s） | 两种 A3 传输里更慢的一种 |
| 跨机带宽 | ×1/4、×1/10 | 【注入】 |
| 网卡背景流量 | 每节点出口与入口被占用 均值 30% / 50% / 70%，各节点取 均值 × U(0.5, 1.5)，上限 95% | 【注入】，代表 PD 间 KV 传输等其他流量 |
| KV 传输字节 | ×4、×8；HBM 与池按 token 容量不变 | 【注入】，只放大传输，模拟非 MLA / KV 大的模型的读池代价 |
| 最坏组合 | HBM 1/4 + KV 传输 ×8 + 跨机带宽 1/10 + 背景 70% | 【注入】 |
| 负载倍数 | 1.0、1.5、2.0：会话到达率 × 倍数 | 【注入】；回放器本就从 trace 会话模板有放回抽样并加盐隔离，提高到达率等价于复制会话，会话内间隔与复用不变，只增加并发工作集；没有压缩 trace 时间 |
| 网格纵轴 | 池 3.5 / 7 / 14 TB（HBM 296 GB）；HBM 296 / 148 / 74 GB（池 14 TB） | HBM 148 GB ≈ `gpu_memory_utilization` 0.70，74 GB ≈ 0.63 |
| 增益口径 | 相对共享池 LRU（哈希条带、单副本、主线路由）；保留 = KVCM 哈希放置 + 主线路由；+局部性 = 写本机 + 热页定向副本 + 预测 TTFT 路由；对照 = 共享池 + 写本机 + 预测 TTFT 路由 | 达标阈值：prefill NPU 省 ≥ 5% 或 TTFT P95 降 ≥ 10%；共享池基线 prefill 需求 > 224 NPU 视为过载，只看 NPU |
| Zipf 冷热重扫 | α = 0.6，压力点 跨机带宽 1/10 与 最坏组合 | 截止时间约束，只保留 2 个点 |

### 8. 热点复制增益场景（`kvcm_sim/hotspot.py`，全部【注入】）

| 参数 | 取值 | 说明 |
|---|---|---|
| 负载 | 合成：每会话均匀选 1 篇共享长文档（256 页 = 128K token，跨会话共享），1–4 轮问答，每轮 +2 页私有问题 +1 页输出 | 【注入】；不改原有 trace |
| 热集合 | 集群 HBM 的 2×（主扫描，617 篇 / 切片）与 0.5×（对照，只跑 1 个热节点） | 2× 时热文档在 HBM 里互相挤出，读落到池上 |
| 热点集中 | 写本机放置下，热文档主副本固定在 n_hot = 1、2、3、4、7、14 个节点 | 等价于这几台节点上的加载器写入；扁平哈希池按键条带化，不受影响 |
| 到达率 | 202 会话/s（全规模），在扁平池上标定 | 全网池读需求 ≈ 全网 RoCE 出口容量的 20%（标定目标 30%，HBM 抖动使需求对到达率非线性）；n_hot = 1 时热节点出口需求 ≈ 270% |
| 传输与链路 | RoCE（跨机 23.8 GB/s、本机 H2D 47 GB/s），每节点出口 / 入口 / H2D FCFS 排队 | 同 §7 |
| 回放窗口 | 3 h（前 1 h 预热），切片 1/32 | 截止时间裁剪 |
| 变体 | 扁平哈希池；写本机；写本机 + 被动副本；写本机 + 热点复制（TokenLake，复制到出口最闲节点）；只路由（共享池或 KVCM 保留 + 预测 TTFT 路由，不复制）；KVCM（热页定向副本 + 预测 TTFT 路由） | 复制门控同 §6：r = ⌈λ_p · τ_req / ρ⌉，ρ = 0.5 |

### 9. 6 节点保留收益主口径（`run.py --anchor lru --pool-tb`，结果见 [§4](#4-增益一主动生命周期管理6-节点主口径与缺口闭合分析)）

14 节点主线（§2、§4）保留为基线，不覆盖。只改下表各项，其余（模型、KV 字节、HBM 预算、TTFT 拟合、路由、hook、钉住预算、回放窗口）与 §1–§5 相同。

| 参数 | 取值 | 说明 |
|---|---|---|
| 规模 | 6 节点 × 16 die = 96 NPU，6 个实例 | 用户给定（2026-11-27）；环境变量 `KVCM_NODES=6` |
| HBM KV | 每实例 296 GB，全集群 1.776 TB | 每实例与 §2 相同 |
| DRAM 池标称 | 6 TB（6 节点 × 1 TB） | 扫描点 0.18、0.44、0.89、1.78、3.55、6 TB（约 0.1、0.25、0.5、1、2 倍集群 HBM 与标称），横轴直接写 TB |
| 大池敏感性 | 9、12 TB | **超过 6 节点 × 1 TB 标称配置**，只用于验证 6 TB 仍有差距的 trace 在大池下是否收敛；没有降低到达率 |
| 负载锚点（主口径） | 每条 trace 分别标定到达率，使 **6 TB 共享池 LRU 的实际 prefill NPU 占用 = 70%** | 用户选定（2026-11-27）；迭代外推到相对误差 < 0.5%，seed 1。替代“理想命中下占 70%”：后者让 Claude Code 在 1.78 TB 需要 204% NPU（粗扫留在 `results/n6/ideal_anchor_coarse/`，只作记录） |
| 负载锚点（敏感性） | 同一锚点取 60% | seed 1 |
| 到达率（全规模） | Claude Code 5,123 会话/h（14 节点主线的 0.471 倍）；Codex 35,336（0.596）；Qwen coder 928,967（0.571） | 由锚点标定 |
| 策略 | 共享池 LRU、KVCM 现实 hook、KVCM 理想 hook | per-instance LRU 与消融不在本口径 |
| seed | 1、2、3（主口径）；敏感性与切片对照只跑 seed 1 | 表中命中率给 seed 均值与极差 |
| 切片 | k = 32（6 节点下每实例负载约为 14 节点 k=32 的 1.1–1.4 倍）；对照 k = 16，池 0.44、1.78、6 TB，到达率同 k = 32 | |
| 过载标记 | prefill NPU 利用率 > 100% 的格子标“过载” | TTFT 为分析式、不含排队，过载格的 P95 偏乐观；仿真里算力不反馈到命中率，命中率与 NPU 差仍有效 |
| 理论命中上限 | 回放记录的 `ideal_hit_rate`：无限容量、全局共享下的前缀命中率，只剩每个 block 首次出现的必然 miss（预热期见过的 key 算见过，decode 输出 KV 入缓存） | 只随 seed 变；`report_n6.ceiling` 取 seed 均值，不硬编码 |
| 缺口闭合率 | （hook − LRU）/（上限 − LRU），按 seed 配对，取 seed 均值之比，另给逐 seed 最小–最大 | `report_n6.closure` → `results/n6/closure.json` |
| 闭合率分母阈值 | LRU 缺口 ≥ 0.5 pt 正常给出；0.2–0.5 pt 只作参考；< 0.2 pt 视为 LRU 已触顶、不给比值 | 0.5 pt 以上逐 seed 比值波动在 ±5 个百分点内；0.2–0.5 pt 时 Claude Code 12 TB 已扩到 71–85%；本次取值，可调（`GAP_OK`、`GAP_MIN`） |

---

## 4. 增益一：主动生命周期管理（6 节点主口径与缺口闭合分析）

只看保留收益（池保活 + 零引用优先），不涉及冷热复制、局部性与 PD。14 节点结果（见 [§8 附录](#8-附录14-节点基线回放全量结果)）保留为基线，不覆盖。参数见 [§3](#3-全量参数与假设溯源表) 第 9 节，图在 `results/figures/n6/`。

```bash
cd kvcm/sim
R="env KVCM_NODES=6 PYTHONPATH=. python3 -m kvcm_sim.run --util 0.7 --anchor lru --policies shared,kvcm-real,kvcm-oracle"
$R --trace cc256k --k 32 --out results/n6 --pool-tb 0.18,0.44,0.89,1.78,3.55,6 --seeds 1,2,3 --jobs 2   # 主口径（Codex / Qwen 同）
$R --trace cc256k --k 32 --out results/n6 --pool-tb 9,12 --seeds 1,2,3 --jobs 2                       # 大池敏感性（超标称）
$R --trace cc256k --k 16 --rate-k 32 --out results/n6 --pool-tb 0.44,1.78,6 --jobs 2                  # 切片对照
env KVCM_NODES=6 PYTHONPATH=. python3 -m kvcm_sim.run --trace cc256k --util 0.6 --anchor lru \
    --policies shared,kvcm-real,kvcm-oracle --k 32 --out results/n6/u60 --pool-tb 0.18,0.44,0.89,1.78,3.55,6  # 60% 敏感性
PYTHONPATH=. python3 -m kvcm_sim.report_n6                                                       # summary.md、closure.json、figures/n6/*.png
```

**设定**：DeepSeek-V4.1-Flash，BF16 KV 3,200 B/token；A3 6 节点 × 16 die = 96 NPU；每实例 HBM 296 GB（共 1.78 TB），引擎纯 LRU；KVCM 只管 DRAM 池。三种策略：共享池 LRU、KVCM 现实 hook、KVCM 理想 hook。池容量直接用 TB：0.18、0.44、0.89、1.78、3.55、6 TB（6 TB = 6 节点 × 1 TB 标称）。

**负载锚点**：每条 trace 分别标定到达率，使 6 TB 共享池 LRU 的实际 prefill NPU 占用为 70%（seed 1；seed 1/2/3 均值 67–70%）。结果是 Claude Code 5,123 会话/h、Codex 35,336、Qwen coder 928,967，分别为 14 节点主线的 0.471、0.596、0.571 倍。最初试过的“理想命中下占 70%”锚点会让 Claude Code 在 1.78 TB 需要 204% NPU，已弃用，粗扫留在 `results/n6/ideal_anchor_coarse/` 作记录。

### 结论

**三条 trace 都呈现“小池三者相同、中池理想 hook 拉开、大池收敛”。理想 hook 的收益集中在池 ≈ 0.5–2 倍集群 HBM（0.89–3.55 TB）。现实 hook 基本拿不到这部分收益：在 3.55 TB 及以上反而比共享池 LRU 低 0.1–1.4 pt。**

1. **Claude Code**：池 ≤ 0.44 TB 时三者都是 90.2%。理想 hook 在 1.78 TB 拉开最多：命中 92.71% 对 90.86%（+1.86 pt），prefill NPU 98.0 对 121.5（−19.3%），TTFT P95 1.71 s 对 2.84 s（−40%）；3.55 TB 时 +0.78 pt、NPU −13.6%；6 TB 时 +0.55 pt、NPU −11.1%。6 TB 仍有差距，所以补了大池敏感性（**超过 6 节点 × 1 TB 标称，只用于验证收敛，没有降低到达率**）：9 TB 时 +0.36 pt，12 TB 时 +0.24 pt，三者逐步收敛。现实 hook 在 6 TB 比 LRU 低 0.35 pt（NPU +6.9%）。
2. **Codex**：池 ≤ 0.89 TB 时三者差 < 0.1 pt。理想 hook 只在 1.78 TB 拉开：96.51% 对 96.02%（+0.49 pt，NPU −9.9%，P95 −1.5%）。3.55 TB 起三者完全相同（96.56%，已到理想上限）。
3. **Qwen coder**：池 ≤ 0.44 TB 时三者都是 60.0%。理想 hook 在 0.89–1.78 TB 拉开最多：+5.0–5.1 pt，NPU −9.3%，P95 −6.3%；3.55 TB 时 +2.09 pt；6 TB 时 +0.85 pt（NPU −1.8%）。大池敏感性：9 TB 时 +0.27 pt，12 TB 时 +0.10 pt，收敛。现实 hook 在 6 TB 比 LRU 低 1.35 pt。
4. **过载（如实标记）**：Claude Code 在池 ≤ 1.78 TB 时共享池 LRU 需要 127–136% NPU（每次 miss 的长上下文 prefill 很贵，实际命中 90.1–90.9% 远低于理想 96.3%）；理想 hook 在 1.78 TB 把它降到 102%。Codex 在 0.18 TB 为 102%。Qwen coder 全程 ≤ 83%。TTFT 为分析式、不含排队，过载格的 P95 偏乐观；命中率与 NPU 差不受影响。
5. **60% 锚点敏感性**（seed 1）：形态不变。Claude Code 1.78 TB 理想 hook +1.36 pt、NPU −17.1%，过载只剩池 ≤ 1.78 TB 的 102–111%；Qwen coder 0.89–1.78 TB +4.3–4.8 pt；Codex 负载更轻后只剩 1.78 TB +0.13 pt（NPU −2.9%），全程不过载。
6. **切片对照**（k=16 对 k=32，seed 1，池 0.44 / 1.78 / 6 TB）：Claude Code 绝对命中率差 ≤ 0.2 pt。Qwen coder 的绝对命中率在 k=16 下高 1.1–2.7 pt（HBM 层切片偏差），但策略之间的差距基本不变（1.78 TB 理想 hook − LRU：k=32 +5.02 pt，k=16 +4.93 pt）。所以 Qwen coder 的绝对命中率要带约 2–3 pt 的切片不确定度，增益结论不受影响。Codex 类似：0.44 TB 绝对命中率在 k=16 下高 1.1 pt，1.78 TB 理想 hook − LRU 为 k=32 +0.54 pt、k=16 +0.45 pt，6 TB 两者相同。
7. **seed 波动**：命中率 seed 极差一半 ≤ 0.34 pt（Claude Code），≤ 0.18 pt（Codex），≤ 0.09 pt（Qwen coder），小于中池的理想 hook 增益。
8. **距理论上限的缺口与闭合率**（图 [`results/figures/n6/n6_gap_to_ceiling.png`](results/figures/n6/n6_gap_to_ceiling.png)，三张主图的命中率面板也画了上限线）：理论上限 = 无限容量、全局共享下只剩首轮必然 miss，从回放记录计算，Claude Code 96.10%、Codex 96.56%、Qwen coder 70.98%（seed 均值）。闭合率 =（hook − LRU）/（上限 − LRU），按 seed 配对。理想 hook 闭合率：Claude Code 1.78 / 3.55 / 6 TB 为 35% / 52% / 68%；Codex 1.78 TB 为 91%；Qwen coder 0.89–1.78 TB 为 46–48%，6 TB 为 40%。现实 hook 中小池 0–5%，大池为负（Claude Code 6 TB −43%，Qwen coder 6 TB −63%）。LRU 缺口 < 0.2 pt 视为触顶、不给比值（Codex ≥ 3.55 TB 缺口恰为 0）；0.2–0.5 pt 只作参考（Claude Code 9 / 12 TB、Qwen coder 12 TB），因为分母趋零时比值被 seed 噪声放大（Claude Code 12 TB 逐 seed 71–85%）。闭合率要和绝对缺口一起读：Qwen coder 12 TB 的 35% 只对应 0.10 pt。逐点数据在 `results/n6/closure.json`。


### 4.1 6 节点全量实验数据表与图表（由 `kvcm_sim.report_n6` 生成）

### 到达率标定

锚点：6 TB 共享池 LRU 的实际 prefill NPU 占用（迭代外推到相对误差 < 0.5%，seed 1）。比值相对 14 节点主线（理想命中下占 50%）的到达率。被弃用的“理想命中下占 70%”锚点（约 0.595×）会让 Claude Code 在 1.78 TB 需要 204% NPU，见 `ideal_anchor_coarse/`。

| trace | 14 节点主线（会话/h） | 6 节点 70%（主口径） | 比值 | 6 节点 60%（敏感性） | 比值 |
|---|---:|---:|---:|---:|---:|
| AgentX Claude Code (cc-traces-weka-062126-256k) | 10,871 | 5,123 | 0.471 | 4,571 | 0.420 |
| Codex × SWE-bench Pro (合成时间线) | 59,259 | 35,336 | 0.596 | 30,265 | 0.511 |
| Qwen-Bailian coder | 1,626,604 | 928,967 | 0.571 | 803,520 | 0.494 |

### 理论命中上限与缺口闭合率

理论上限 = 无限容量、全局共享下的前缀命中率（只剩每个 block 首次出现的必然 miss；预热期见过的 key 也算见过，decode 输出 KV 入缓存，与主口径一致），从回放记录的 `ideal_hit_rate` 计算。它只随 seed 变，与池容量和策略无关。闭合率 =（hook − LRU）/（上限 − LRU），按 seed 配对，取 seed 均值之比，括号为逐 seed 最小–最大。LRU 缺口 < 0.2 pt 视为已触顶、不给比值；0.2–0.5 pt 只作参考（分母趋零时比值被 seed 噪声放大）。逐点数据在 `closure.json`。

![n6_gap_to_ceiling](results/figures/n6/n6_gap_to_ceiling.png)

| trace | 理论上限（seed 均值） | seed 最小–最大 |
|---|---:|---:|
| AgentX Claude Code (cc-traces-weka-062126-256k) | 96.10% | 95.90%–96.31% |
| Codex × SWE-bench Pro (合成时间线) | 96.56% | 96.54%–96.57% |
| Qwen-Bailian coder | 70.98% | 70.93%–71.04% |

### AgentX Claude Code (cc-traces-weka-062126-256k)

![n6_cc256k](results/figures/n6/n6_cc256k.png)


##### 主口径：70% NPU 标定，k=32，seed 均值（± 为 seed 极差的一半）

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 90.16% ±0.33 | 90.14% | 130.4 | 136%（过载） | 3.44 | — | — | — | 1,2,3 |
| 0.18 | KVCM（现实 hook） | 90.16% ±0.33 | 90.14% | 130.4 | 136%（过载） | 3.44 | -0.00 | +0.0% | +0.0% | 1,2,3 |
| 0.18 | KVCM（理想 hook） | 90.16% ±0.34 | 90.14% | 130.4 | 136%（过载） | 3.44 | -0.00 | +0.0% | +0.0% | 1,2,3 |
| 0.44 | 共享池 LRU | 90.18% ±0.33 | 90.14% | 130.1 | 136%（过载） | 3.42 | — | — | — | 1,2,3 |
| 0.44 | KVCM（现实 hook） | 90.19% ±0.33 | 90.14% | 130.1 | 135%（过载） | 3.42 | +0.01 | -0.1% | -0.2% | 1,2,3 |
| 0.44 | KVCM（理想 hook） | 90.18% ±0.33 | 90.14% | 130.1 | 136%（过载） | 3.42 | -0.00 | +0.0% | -0.1% | 1,2,3 |
| 0.89 | 共享池 LRU | 90.19% ±0.33 | 90.14% | 130.0 | 135%（过载） | 3.41 | — | — | — | 1,2,3 |
| 0.89 | KVCM（现实 hook） | 90.23% ±0.34 | 90.14% | 129.5 | 135%（过载） | 3.35 | +0.04 | -0.4% | -1.9% | 1,2,3 |
| 0.89 | KVCM（理想 hook） | 90.46% ±0.29 | 90.14% | 126.6 | 132%（过载） | 3.15 | +0.27 | -2.6% | -7.7% | 1,2,3 |
| 1.78 | 共享池 LRU | 90.86% ±0.27 | 90.14% | 121.5 | 127%（过载） | 2.84 | — | — | — | 1,2,3 |
| 1.78 | KVCM（现实 hook） | 90.85% ±0.26 | 90.14% | 121.7 | 127%（过载） | 2.79 | -0.00 | +0.2% | -1.9% | 1,2,3 |
| 1.78 | KVCM（理想 hook） | 92.71% ±0.22 | 90.14% | 98.0 | 102%（过载） | 1.71 | +1.86 | -19.3% | -39.8% | 1,2,3 |
| 3.55 | 共享池 LRU | 94.59% ±0.26 | 90.14% | 73.4 | 76% | 1.25 | — | — | — | 1,2,3 |
| 3.55 | KVCM（现实 hook） | 94.36% ±0.28 | 90.14% | 76.3 | 79% | 1.30 | -0.23 | +3.9% | +3.9% | 1,2,3 |
| 3.55 | KVCM（理想 hook） | 95.36% ±0.20 | 90.14% | 63.5 | 66% | 1.11 | +0.78 | -13.6% | -10.8% | 1,2,3 |
| 6 | 共享池 LRU | 95.28% ±0.22 | 90.14% | 64.6 | 67% | 1.12 | — | — | — | 1,2,3 |
| 6 | KVCM（现实 hook） | 94.93% ±0.27 | 90.14% | 69.0 | 72% | 1.18 | -0.35 | +6.9% | +5.1% | 1,2,3 |
| 6 | KVCM（理想 hook） | 95.83% ±0.21 | 90.14% | 57.4 | 60% | 1.04 | +0.55 | -11.1% | -7.6% | 1,2,3 |
| 9（超标称） | 共享池 LRU | 95.60% ±0.22 | 90.14% | 60.4 | 63% | 1.06 | — | — | — | 1,2,3 |
| 9（超标称） | KVCM（现实 hook） | 95.48% ±0.24 | 90.14% | 62.0 | 65% | 1.09 | -0.12 | +2.6% | +1.9% | 1,2,3 |
| 9（超标称） | KVCM（理想 hook） | 95.96% ±0.20 | 90.14% | 55.8 | 58% | 1.01 | +0.36 | -7.7% | -5.1% | 1,2,3 |
| 12（超标称） | 共享池 LRU | 95.79% ±0.22 | 90.14% | 58.0 | 60% | 1.03 | — | — | — | 1,2,3 |
| 12（超标称） | KVCM（现实 hook） | 95.72% ±0.23 | 90.14% | 58.8 | 61% | 1.04 | -0.06 | +1.4% | +0.9% | 1,2,3 |
| 12（超标称） | KVCM（理想 hook） | 96.03% ±0.19 | 90.14% | 54.9 | 57% | 1.00 | +0.24 | -5.3% | -3.7% | 1,2,3 |

##### 大池收敛检查（理想 hook / 现实 hook 相对共享池 LRU）

| 池 TB | 理想 hook 命中率差（pt） | 理想 hook NPU 差 | 现实 hook 命中率差（pt） | 现实 hook NPU 差 |
|---:|---:|---:|---:|---:|
| 3.55 | +0.78 | -13.6% | -0.23 | +3.9% |
| 6 | +0.55 | -11.1% | -0.35 | +6.9% |
| 9（超标称） | +0.36 | -7.7% | -0.12 | +2.6% |
| 12（超标称） | +0.24 | -5.3% | -0.06 | +1.4% |

##### 距理论上限的缺口与闭合率（主口径）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 96.10% | 5.939 | 5.940 | 5.940 | 0% | 0% |  |
| 0.44 | 96.10% | 5.916 | 5.910 | 5.916 | 0% | 0% |  |
| 0.89 | 96.10% | 5.905 | 5.863 | 5.633 | 5%（4% ~ 5%） | 1% |  |
| 1.78 | 96.10% | 5.241 | 5.246 | 3.384 | 35%（35% ~ 36%） | 0% |  |
| 3.55 | 96.10% | 1.510 | 1.738 | 0.732 | 52%（49% ~ 54%） | -15%（-16% ~ -14%） |  |
| 6 | 96.10% | 0.817 | 1.166 | 0.265 | 68%（66% ~ 69%） | -43%（-46% ~ -36%） |  |
| 9（超标称） | 96.10% | 0.496 | 0.618 | 0.136 | 73%（70% ~ 74%） | -25%（-28% ~ -22%） | （只作参考） |
| 12（超标称） | 96.10% | 0.309 | 0.372 | 0.066 | 79%（71% ~ 85%） | -20%（-24% ~ -17%） | （只作参考） |

##### 敏感性：60% NPU 标定，k=32，seed 1

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 91.78% | 91.77% | 106.8 | 111%（过载） | 2.37 | — | — | — | 1 |
| 0.18 | KVCM（现实 hook） | 91.78% | 91.77% | 106.8 | 111%（过载） | 2.37 | -0.00 | +0.0% | +0.0% | 1 |
| 0.18 | KVCM（理想 hook） | 91.78% | 91.77% | 106.8 | 111%（过载） | 2.37 | -0.00 | +0.0% | +0.1% | 1 |
| 0.44 | 共享池 LRU | 91.79% | 91.77% | 106.6 | 111%（过载） | 2.35 | — | — | — | 1 |
| 0.44 | KVCM（现实 hook） | 91.80% | 91.77% | 106.6 | 111%（过载） | 2.34 | +0.01 | -0.1% | -0.2% | 1 |
| 0.44 | KVCM（理想 hook） | 91.79% | 91.77% | 106.6 | 111%（过载） | 2.35 | -0.00 | +0.0% | +0.0% | 1 |
| 0.89 | 共享池 LRU | 91.79% | 91.77% | 106.6 | 111%（过载） | 2.35 | — | — | — | 1 |
| 0.89 | KVCM（现实 hook） | 91.83% | 91.77% | 106.2 | 111%（过载） | 2.30 | +0.03 | -0.4% | -2.1% | 1 |
| 0.89 | KVCM（理想 hook） | 92.06% | 91.77% | 103.3 | 108%（过载） | 2.15 | +0.27 | -3.0% | -8.3% | 1 |
| 1.78 | 共享池 LRU | 92.47% | 91.77% | 98.1 | 102%（过载） | 1.97 | — | — | — | 1 |
| 1.78 | KVCM（现实 hook） | 92.39% | 91.77% | 99.3 | 103%（过载） | 1.97 | -0.09 | +1.3% | -0.0% | 1 |
| 1.78 | KVCM（理想 hook） | 93.83% | 91.77% | 81.3 | 85% | 1.42 | +1.36 | -17.1% | -28.0% | 1 |
| 3.55 | 共享池 LRU | 95.12% | 91.77% | 64.8 | 68% | 1.17 | — | — | — | 1 |
| 3.55 | KVCM（现实 hook） | 94.86% | 91.77% | 68.1 | 71% | 1.22 | -0.27 | +5.1% | +3.7% | 1 |
| 3.55 | KVCM（理想 hook） | 95.81% | 91.77% | 56.2 | 59% | 1.05 | +0.69 | -13.3% | -10.3% | 1 |
| 6 | 共享池 LRU | 95.69% | 91.77% | 57.8 | 60% | 1.07 | — | — | — | 1 |
| 6 | KVCM（现实 hook） | 95.47% | 91.77% | 60.5 | 63% | 1.10 | -0.22 | +4.7% | +3.7% | 1 |
| 6 | KVCM（理想 hook） | 96.12% | 91.77% | 52.4 | 55% | 1.00 | +0.42 | -9.3% | -6.4% | 1 |

##### 距理论上限的缺口与闭合率（60% 敏感性，seed 1）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 96.33% | 4.555 | 4.555 | 4.557 | 0% | 0% |  |
| 0.44 | 96.33% | 4.542 | 4.536 | 4.544 | 0% | 0% |  |
| 0.89 | 96.33% | 4.537 | 4.503 | 4.270 | 6% | 1% |  |
| 1.78 | 96.33% | 3.859 | 3.945 | 2.499 | 35% | -2% |  |
| 3.55 | 96.33% | 1.207 | 1.476 | 0.519 | 57% | -22% |  |
| 6 | 96.33% | 0.641 | 0.859 | 0.216 | 66% | -34% |  |

##### 切片对照（k=32 对 k=16，seed 1）

| 池 TB | 策略 | 命中率 k=32 | 命中率 k=16 | 差（pt） | NPU k=32 | NPU k=16 |
|---:|---|---:|---:|---:|---:|---:|
| 0.44 | 共享池 LRU | 90.61% | 90.45% | -0.16 | 136.4 | 134.1 |
| 0.44 | KVCM（现实 hook） | 90.62% | 90.45% | -0.16 | 136.3 | 134.1 |
| 0.44 | KVCM（理想 hook） | 90.61% | 90.44% | -0.17 | 136.3 | 134.3 |
| 1.78 | 共享池 LRU | 91.21% | 91.00% | -0.20 | 128.0 | 126.7 |
| 1.78 | KVCM（现实 hook） | 91.20% | 91.00% | -0.20 | 128.3 | 126.9 |
| 1.78 | KVCM（理想 hook） | 92.99% | 92.84% | -0.15 | 103.3 | 102.1 |
| 6 | 共享池 LRU | 95.53% | 95.46% | -0.07 | 67.2 | 66.0 |
| 6 | KVCM（现实 hook） | 95.25% | 95.13% | -0.12 | 71.1 | 70.5 |
| 6 | KVCM（理想 hook） | 96.06% | 96.01% | -0.05 | 59.7 | 58.5 |

### Codex × SWE-bench Pro (合成时间线)

![n6_codex](results/figures/n6/n6_codex.png)


##### 主口径：70% NPU 标定，k=32，seed 均值（± 为 seed 极差的一半）

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 94.56% ±0.16 | 94.49% | 98.0 | 102%（过载） | 0.79 | — | — | — | 1,2,3 |
| 0.18 | KVCM（现实 hook） | 94.58% ±0.16 | 94.49% | 97.7 | 102%（过载） | 0.78 | +0.02 | -0.3% | -0.3% | 1,2,3 |
| 0.18 | KVCM（理想 hook） | 94.59% ±0.16 | 94.49% | 97.5 | 102%（过载） | 0.78 | +0.03 | -0.5% | -0.5% | 1,2,3 |
| 0.44 | 共享池 LRU | 94.70% ±0.17 | 94.49% | 95.7 | 100% | 0.77 | — | — | — | 1,2,3 |
| 0.44 | KVCM（现实 hook） | 94.79% ±0.16 | 94.49% | 94.3 | 98% | 0.76 | +0.09 | -1.4% | -1.1% | 1,2,3 |
| 0.44 | KVCM（理想 hook） | 94.77% ±0.16 | 94.49% | 94.7 | 99% | 0.76 | +0.07 | -1.1% | -1.1% | 1,2,3 |
| 0.89 | 共享池 LRU | 95.08% ±0.18 | 94.49% | 89.9 | 94% | 0.74 | — | — | — | 1,2,3 |
| 0.89 | KVCM（现实 hook） | 95.08% ±0.17 | 94.49% | 89.9 | 94% | 0.73 | +0.01 | -0.1% | -0.4% | 1,2,3 |
| 0.89 | KVCM（理想 hook） | 95.09% ±0.17 | 94.49% | 89.8 | 94% | 0.73 | +0.02 | -0.2% | -0.4% | 1,2,3 |
| 1.78 | 共享池 LRU | 96.02% ±0.08 | 94.49% | 75.4 | 79% | 0.69 | — | — | — | 1,2,3 |
| 1.78 | KVCM（现实 hook） | 96.01% ±0.09 | 94.49% | 75.6 | 79% | 0.69 | -0.01 | +0.3% | -0.1% | 1,2,3 |
| 1.78 | KVCM（理想 hook） | 96.51% ±0.03 | 94.49% | 67.9 | 71% | 0.68 | +0.49 | -9.9% | -1.5% | 1,2,3 |
| 3.55 | 共享池 LRU | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | — | — | — | 1,2,3 |
| 3.55 | KVCM（现实 hook） | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | +0.00 | +0.0% | +0.0% | 1,2,3 |
| 3.55 | KVCM（理想 hook） | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | +0.00 | +0.0% | +0.0% | 1,2,3 |
| 6 | 共享池 LRU | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | — | — | — | 1,2,3 |
| 6 | KVCM（现实 hook） | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | +0.00 | +0.0% | +0.0% | 1,2,3 |
| 6 | KVCM（理想 hook） | 96.56% ±0.02 | 94.49% | 67.1 | 70% | 0.67 | +0.00 | +0.0% | +0.0% | 1,2,3 |

##### 大池收敛检查（理想 hook / 现实 hook 相对共享池 LRU）

| 池 TB | 理想 hook 命中率差（pt） | 理想 hook NPU 差 | 现实 hook 命中率差（pt） | 现实 hook NPU 差 |
|---:|---:|---:|---:|---:|
| 3.55 | +0.00 | +0.0% | +0.00 | +0.0% |
| 6 | +0.00 | +0.0% | +0.00 | +0.0% |

##### 距理论上限的缺口与闭合率（主口径）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 96.56% | 1.999 | 1.980 | 1.968 | 2%（1% ~ 2%） | 1% |  |
| 0.44 | 96.56% | 1.855 | 1.766 | 1.786 | 4%（3% ~ 4%） | 5% |  |
| 0.89 | 96.56% | 1.480 | 1.474 | 1.465 | 1%（0% ~ 2%） | 0%（-1% ~ 1%） |  |
| 1.78 | 96.56% | 0.536 | 0.549 | 0.050 | 91%（86% ~ 95%） | -2%（-4% ~ 0%） |  |
| 3.55 | 96.56% | 0.000 | 0.000 | 0.000 | — | — | LRU 已触顶 |
| 6 | 96.56% | 0.000 | 0.000 | 0.000 | — | — | LRU 已触顶 |

##### 敏感性：60% NPU 标定，k=32，seed 1

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 95.65% | 95.58% | 70.1 | 73% | 0.70 | — | — | — | 1 |
| 0.18 | KVCM（现实 hook） | 95.67% | 95.58% | 69.9 | 73% | 0.70 | +0.02 | -0.4% | -0.0% | 1 |
| 0.18 | KVCM（理想 hook） | 95.67% | 95.58% | 69.8 | 73% | 0.70 | +0.02 | -0.5% | -0.1% | 1 |
| 0.44 | 共享池 LRU | 95.78% | 95.58% | 68.3 | 71% | 0.69 | — | — | — | 1 |
| 0.44 | KVCM（现实 hook） | 95.83% | 95.58% | 67.7 | 71% | 0.69 | +0.05 | -0.9% | -0.2% | 1 |
| 0.44 | KVCM（理想 hook） | 95.84% | 95.58% | 67.6 | 70% | 0.69 | +0.06 | -1.1% | -0.3% | 1 |
| 0.89 | 共享池 LRU | 96.09% | 95.58% | 64.2 | 67% | 0.68 | — | — | — | 1 |
| 0.89 | KVCM（现实 hook） | 96.08% | 95.58% | 64.3 | 67% | 0.68 | -0.01 | +0.2% | +0.0% | 1 |
| 0.89 | KVCM（理想 hook） | 96.07% | 95.58% | 64.5 | 67% | 0.68 | -0.02 | +0.5% | +0.0% | 1 |
| 1.78 | 共享池 LRU | 96.44% | 95.58% | 59.5 | 62% | 0.68 | — | — | — | 1 |
| 1.78 | KVCM（现实 hook） | 96.44% | 95.58% | 59.5 | 62% | 0.68 | -0.00 | +0.0% | +0.0% | 1 |
| 1.78 | KVCM（理想 hook） | 96.57% | 95.58% | 57.7 | 60% | 0.68 | +0.13 | -2.9% | -0.3% | 1 |
| 3.55 | 共享池 LRU | 96.57% | 95.58% | 57.7 | 60% | 0.68 | — | — | — | 1 |
| 3.55 | KVCM（现实 hook） | 96.57% | 95.58% | 57.7 | 60% | 0.68 | +0.00 | +0.0% | +0.0% | 1 |
| 3.55 | KVCM（理想 hook） | 96.57% | 95.58% | 57.7 | 60% | 0.68 | +0.00 | +0.0% | +0.0% | 1 |
| 6 | 共享池 LRU | 96.57% | 95.58% | 57.7 | 60% | 0.68 | — | — | — | 1 |
| 6 | KVCM（现实 hook） | 96.57% | 95.58% | 57.7 | 60% | 0.68 | +0.00 | +0.0% | +0.0% | 1 |
| 6 | KVCM（理想 hook） | 96.57% | 95.58% | 57.7 | 60% | 0.68 | +0.00 | +0.0% | +0.0% | 1 |

##### 距理论上限的缺口与闭合率（60% 敏感性，seed 1）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 96.57% | 0.925 | 0.906 | 0.900 | 3% | 2% |  |
| 0.44 | 96.57% | 0.790 | 0.743 | 0.732 | 7% | 6% |  |
| 0.89 | 96.57% | 0.481 | 0.490 | 0.502 | -4% | -2% | （只作参考） |
| 1.78 | 96.57% | 0.127 | 0.129 | 0.000 | — | — | LRU 已触顶 |
| 3.55 | 96.57% | 0.000 | 0.000 | 0.000 | — | — | LRU 已触顶 |
| 6 | 96.57% | 0.000 | 0.000 | 0.000 | — | — | LRU 已触顶 |

##### 切片对照（k=32 对 k=16，seed 1）

| 池 TB | 策略 | 命中率 k=32 | 命中率 k=16 | 差（pt） | NPU k=32 | NPU k=16 |
|---:|---|---:|---:|---:|---:|---:|
| 0.44 | 共享池 LRU | 94.54% | 95.71% | +1.17 | 98.8 | 79.9 |
| 0.44 | KVCM（现实 hook） | 94.64% | 95.73% | +1.09 | 97.3 | 79.7 |
| 0.44 | KVCM（理想 hook） | 94.61% | 95.72% | +1.11 | 97.7 | 79.7 |
| 1.78 | 共享池 LRU | 95.94% | 96.10% | +0.16 | 77.0 | 73.9 |
| 1.78 | KVCM（现实 hook） | 95.91% | 96.10% | +0.19 | 77.5 | 74.0 |
| 1.78 | KVCM（理想 hook） | 96.48% | 96.55% | +0.06 | 68.6 | 67.1 |
| 6 | 共享池 LRU | 96.57% | 96.55% | -0.02 | 67.2 | 67.0 |
| 6 | KVCM（现实 hook） | 96.57% | 96.55% | -0.02 | 67.2 | 67.0 |
| 6 | KVCM（理想 hook） | 96.57% | 96.55% | -0.02 | 67.2 | 67.0 |

### Qwen-Bailian coder

![n6_qwen_coder](results/figures/n6/n6_qwen_coder.png)


##### 主口径：70% NPU 标定，k=32，seed 均值（± 为 seed 极差的一半）

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 59.99% ±0.08 | 59.99% | 79.7 | 83% | 0.65 | — | — | — | 1,2,3 |
| 0.18 | KVCM（现实 hook） | 60.00% ±0.08 | 59.99% | 79.7 | 83% | 0.65 | +0.00 | -0.0% | -0.0% | 1,2,3 |
| 0.18 | KVCM（理想 hook） | 59.99% ±0.08 | 59.99% | 79.7 | 83% | 0.65 | +0.00 | +0.0% | +0.0% | 1,2,3 |
| 0.44 | 共享池 LRU | 59.99% ±0.08 | 59.99% | 79.7 | 83% | 0.65 | — | — | — | 1,2,3 |
| 0.44 | KVCM（现实 hook） | 60.12% ±0.07 | 59.99% | 79.6 | 83% | 0.65 | +0.12 | -0.2% | -0.0% | 1,2,3 |
| 0.44 | KVCM（理想 hook） | 60.03% ±0.07 | 59.99% | 79.7 | 83% | 0.65 | +0.04 | -0.1% | -0.1% | 1,2,3 |
| 0.89 | 共享池 LRU | 59.99% ±0.08 | 59.99% | 79.7 | 83% | 0.65 | — | — | — | 1,2,3 |
| 0.89 | KVCM（现实 hook） | 60.25% ±0.07 | 59.99% | 79.4 | 83% | 0.65 | +0.26 | -0.5% | -0.0% | 1,2,3 |
| 0.89 | KVCM（理想 hook） | 65.09% ±0.09 | 59.99% | 72.4 | 75% | 0.61 | +5.09 | -9.3% | -6.3% | 1,2,3 |
| 1.78 | 共享池 LRU | 60.59% ±0.03 | 59.99% | 78.9 | 82% | 0.65 | — | — | — | 1,2,3 |
| 1.78 | KVCM（现实 hook） | 60.84% ±0.02 | 59.99% | 78.5 | 82% | 0.65 | +0.25 | -0.5% | +0.2% | 1,2,3 |
| 1.78 | KVCM（理想 hook） | 65.59% ±0.02 | 59.99% | 71.6 | 75% | 0.61 | +5.00 | -9.2% | -6.3% | 1,2,3 |
| 3.55 | 共享池 LRU | 65.86% ±0.02 | 59.99% | 71.2 | 74% | 0.61 | — | — | — | 1,2,3 |
| 3.55 | KVCM（现实 hook） | 65.75% ±0.02 | 59.99% | 71.4 | 74% | 0.61 | -0.12 | +0.2% | +0.7% | 1,2,3 |
| 3.55 | KVCM（理想 hook） | 67.95% ±0.06 | 59.99% | 68.2 | 71% | 0.59 | +2.09 | -4.3% | -2.7% | 1,2,3 |
| 6 | 共享池 LRU | 68.83% ±0.05 | 59.99% | 66.9 | 70% | 0.58 | — | — | — | 1,2,3 |
| 6 | KVCM（现实 hook） | 67.47% ±0.08 | 59.99% | 68.9 | 72% | 0.59 | -1.35 | +2.9% | +2.3% | 1,2,3 |
| 6 | KVCM（理想 hook） | 69.68% ±0.06 | 59.99% | 65.7 | 68% | 0.57 | +0.85 | -1.8% | -1.5% | 1,2,3 |
| 9（超标称） | 共享池 LRU | 70.22% ±0.06 | 59.99% | 64.9 | 68% | 0.56 | — | — | — | 1,2,3 |
| 9（超标称） | KVCM（现实 hook） | 69.56% ±0.06 | 59.99% | 65.9 | 69% | 0.57 | -0.66 | +1.5% | +1.6% | 1,2,3 |
| 9（超标称） | KVCM（理想 hook） | 70.48% ±0.06 | 59.99% | 64.5 | 67% | 0.56 | +0.27 | -0.6% | -0.6% | 1,2,3 |
| 12（超标称） | 共享池 LRU | 70.68% ±0.05 | 59.99% | 64.2 | 67% | 0.56 | — | — | — | 1,2,3 |
| 12（超标称） | KVCM（现实 hook） | 70.45% ±0.05 | 59.99% | 64.6 | 67% | 0.56 | -0.23 | +0.5% | +0.6% | 1,2,3 |
| 12（超标称） | KVCM（理想 hook） | 70.78% ±0.05 | 59.99% | 64.1 | 67% | 0.56 | +0.10 | -0.2% | -0.2% | 1,2,3 |

##### 大池收敛检查（理想 hook / 现实 hook 相对共享池 LRU）

| 池 TB | 理想 hook 命中率差（pt） | 理想 hook NPU 差 | 现实 hook 命中率差（pt） | 现实 hook NPU 差 |
|---:|---:|---:|---:|---:|
| 3.55 | +2.09 | -4.3% | -0.12 | +0.2% |
| 6 | +0.85 | -1.8% | -1.35 | +2.9% |
| 9（超标称） | +0.27 | -0.6% | -0.66 | +1.5% |
| 12（超标称） | +0.10 | -0.2% | -0.23 | +0.5% |

##### 距理论上限的缺口与闭合率（主口径）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 70.98% | 10.986 | 10.984 | 10.986 | 0% | 0% |  |
| 0.44 | 70.98% | 10.986 | 10.863 | 10.948 | 0% | 1% |  |
| 0.89 | 70.98% | 10.986 | 10.728 | 5.891 | 46%（46% ~ 47%） | 2% |  |
| 1.78 | 70.98% | 10.392 | 10.139 | 5.391 | 48%（48% ~ 49%） | 2%（2% ~ 3%） |  |
| 3.55 | 70.98% | 5.118 | 5.234 | 3.025 | 41%（40% ~ 41%） | -2% |  |
| 6 | 70.98% | 2.152 | 3.505 | 1.302 | 40%（39% ~ 40%） | -63%（-65% ~ -61%） |  |
| 9（超标称） | 70.98% | 0.762 | 1.421 | 0.496 | 35% | -87%（-87% ~ -86%） |  |
| 12（超标称） | 70.98% | 0.302 | 0.531 | 0.197 | 35%（34% ~ 35%） | -76%（-82% ~ -72%） | （只作参考） |

##### 敏感性：60% NPU 标定，k=32，seed 1

| 池 TB | 策略 | 命中率 | 其中 HBM | prefill NPU | NPU 利用率 | TTFT P95 (s) | 命中率差（pt） | NPU 差 | P95 差 | seed |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 共享池 LRU | 60.93% | 60.93% | 68.3 | 71% | 0.65 | — | — | — | 1 |
| 0.18 | KVCM（现实 hook） | 60.94% | 60.93% | 68.3 | 71% | 0.65 | +0.00 | -0.0% | +0.0% | 1 |
| 0.18 | KVCM（理想 hook） | 60.93% | 60.93% | 68.3 | 71% | 0.65 | +0.00 | +0.0% | +0.0% | 1 |
| 0.44 | 共享池 LRU | 60.93% | 60.93% | 68.3 | 71% | 0.65 | — | — | — | 1 |
| 0.44 | KVCM（现实 hook） | 61.04% | 60.93% | 68.1 | 71% | 0.65 | +0.10 | -0.2% | -0.0% | 1 |
| 0.44 | KVCM（理想 hook） | 61.00% | 60.93% | 68.2 | 71% | 0.65 | +0.07 | -0.1% | -0.1% | 1 |
| 0.89 | 共享池 LRU | 60.93% | 60.93% | 68.3 | 71% | 0.65 | — | — | — | 1 |
| 0.89 | KVCM（现实 hook） | 61.15% | 60.93% | 68.0 | 71% | 0.65 | +0.22 | -0.4% | -0.0% | 1 |
| 0.89 | KVCM（理想 hook） | 65.72% | 60.93% | 62.2 | 65% | 0.61 | +4.78 | -8.8% | -5.9% | 1 |
| 1.78 | 共享池 LRU | 61.45% | 60.93% | 67.6 | 70% | 0.64 | — | — | — | 1 |
| 1.78 | KVCM（现实 hook） | 61.72% | 60.93% | 67.3 | 70% | 0.64 | +0.27 | -0.5% | +0.1% | 1 |
| 1.78 | KVCM（理想 hook） | 65.73% | 60.93% | 62.2 | 65% | 0.61 | +4.27 | -8.0% | -5.4% | 1 |
| 3.55 | 共享池 LRU | 66.38% | 60.93% | 61.4 | 64% | 0.60 | — | — | — | 1 |
| 3.55 | KVCM（现实 hook） | 66.24% | 60.93% | 61.6 | 64% | 0.61 | -0.14 | +0.3% | +0.6% | 1 |
| 3.55 | KVCM（理想 hook） | 68.07% | 60.93% | 59.3 | 62% | 0.59 | +1.68 | -3.5% | -2.2% | 1 |
| 6 | 共享池 LRU | 69.15% | 60.93% | 57.9 | 60% | 0.58 | — | — | — | 1 |
| 6 | KVCM（现实 hook） | 67.62% | 60.93% | 59.8 | 62% | 0.60 | -1.52 | +3.3% | +2.7% | 1 |
| 6 | KVCM（理想 hook） | 69.73% | 60.93% | 57.1 | 60% | 0.57 | +0.58 | -1.3% | -1.0% | 1 |

##### 距理论上限的缺口与闭合率（60% 敏感性，seed 1）

| 池 TB | 理论上限 | LRU 缺口（pt） | 现实 hook 缺口 | 理想 hook 缺口 | 理想 hook 闭合率 | 现实 hook 闭合率 | 备注 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0.18 | 71.00% | 10.062 | 10.059 | 10.062 | 0% | 0% |  |
| 0.44 | 71.00% | 10.062 | 9.958 | 9.996 | 1% | 1% |  |
| 0.89 | 71.00% | 10.062 | 9.844 | 5.280 | 48% | 2% |  |
| 1.78 | 71.00% | 9.543 | 9.277 | 5.270 | 45% | 3% |  |
| 3.55 | 71.00% | 4.614 | 4.753 | 2.929 | 37% | -3% |  |
| 6 | 71.00% | 1.850 | 3.373 | 1.265 | 32% | -82% |  |

##### 切片对照（k=32 对 k=16，seed 1）

| 池 TB | 策略 | 命中率 k=32 | 命中率 k=16 | 差（pt） | NPU k=32 | NPU k=16 |
|---:|---|---:|---:|---:|---:|---:|
| 0.44 | 共享池 LRU | 60.09% | 62.81% | +2.72 | 79.9 | 75.7 |
| 0.44 | KVCM（现实 hook） | 60.21% | 62.92% | +2.71 | 79.7 | 75.6 |
| 0.44 | KVCM（理想 hook） | 60.13% | 62.85% | +2.72 | 79.8 | 75.7 |
| 1.78 | 共享池 LRU | 60.60% | 63.12% | +2.52 | 79.1 | 75.3 |
| 1.78 | KVCM（现实 hook） | 60.85% | 63.41% | +2.56 | 78.8 | 74.8 |
| 1.78 | KVCM（理想 hook） | 65.62% | 68.05% | +2.43 | 71.8 | 68.1 |
| 6 | 共享池 LRU | 68.78% | 69.96% | +1.18 | 67.2 | 65.3 |
| 6 | KVCM（现实 hook） | 67.38% | 68.79% | +1.41 | 69.2 | 67.0 |
| 6 | KVCM（理想 hook） | 69.62% | 70.75% | +1.12 | 66.0 | 64.2 |

---

## 5. 增益二：PD 动态转换支撑（14 节点流体模型与切换代价消融）

回答“PD 转换值不值得做、KVCM 池在切换里值多少”。代码在 [`pd/`](pd/)，全量结果见下文，参数见 [§3](#3-全量参数与假设溯源表)「PD 转换」节。对应可行性评估：PR #89（vLLM-Ascend sleep mode 角色切换）+ `../design/D8-joint-scheduling.md` §5.3。

```bash
cd kvcm/sim
PYTHONPATH=. python3 -m pd.run            # 约 10 分钟；读 /tmp/traces 下的 cc256k / qwen_coder 原始 trace
PYTHONPATH=. python3 -m pytest tests -q   # 含 tests/test_pd.py
```

### 方法

- **需求序列（E1）**：会话 Poisson 到达，会话内按 trace 原时间回放（不改数据集时间）；每个 5 分钟窗口算 prefill 需求（`Params.npu_seconds`，命中取 h*）与 decode KV 占用（BF16 3,200 B/token × (n_in + n_out/2)，时长 = n_out × 每步 25 ms）。
- **节点模型**：14 个整数节点，P 节点 prefill 利用率 ≤ 80%；D 节点 KV ≤ 296 GB × 90%（decode 在这组参数下受 HBM 容量约束）；混部节点 prefill 占比 ≤ min(80%, 1 − t_step/TPOT_SLO) = 50%，decode 每步拉长 1/(1−f)。
- **策略**：静态全混部、静态最优 P:D（事后最优）、静态最优 P/D/混部组合、动态 P:D（oracle 前瞻 / 滞后一窗控制器 / 统计判据控制器）、动态三态（oracle）。统计判据按 Evolving Infra（arXiv 2611.12304）§5.2 / 算法 E.3：每个规划窗口（5 或 10 分钟）切成 60 s 切片，候选配比的逐片吞吐收益均值超过 2 倍标准误才切，切换未完成或开始不足 120 s 时跳过。goodput = 过载窗口 ≤ 1% 的最大负载倍数 α。
- **场景**：S0 平稳（未注入）；S1 只变总量；S2 / S2m / S4 只变配比（CC ↔ Qwen coder 组合按正弦变化，强 / 弱 / 2 小时快变）；S3 总量 + 配比；S5 配比阶跃（CC 到达率在 5 分钟内阶跃，P 占比目标 0.5↔0.8，24h 内 3 次、每次持续 4h；Qwen 到达率按 CC 实际需求补齐使总需求≈恒定；因 CC 会话长，P 占比实际约 45–60 分钟完成大部分变化），另报每次阶跃后的过载窗口数与连续过载分钟。**S1–S5 的到达率包络或 trace 组合为人为注入，表和图里都标【注入】**；CC 会话很长，注入的“总量恒定”在实现上会被拖尾抹平，实际总量 CV 见结果表。
- **切换代价分档**：同布局逻辑切换（权重不动，代价≈0）与 PR #89 sleep/wake + host H2D（+30 s，host 510 GB/节点副本从池扣，命中下降按 PR #90 MRC 计）各自 × {KVCM 池丢弃后重读, 无池点对点迁移, 无池排空}；另加“逻辑切换 + 无池快切·丢 KV 重算”（2 s 切换，被切节点 KV 全丢，E4 杀掉重算的 NPU·s 按切换时刻 KV 占用比例摊进之后 5 分钟的 prefill，并统计丢失复用 = 重算 / 命中省下的 NPU·s，对照论文图 3a 的 Arrow 55.5% 与 Evolving Infra 0.3%）。
- **E4（轻量版，非 DES）**：对满载 D 节点的在途 decode 做快照抽样（按 decode 时长加权），算一次 D→P 切换的排空时间、点对点迁移时间、杀掉重算的 NPU·s、池刷尾页与接收方重读量；结果作为 E1 分档的切换耗时。

### 参考实现

- **Dynamo Planner** `components/src/dynamo/planner/core/load_scaling.py::LoadScalingMixin` / `throughput_scaling.py::ThroughputScalingMixin`（见 [`docs/research/dynamo/overview.md`](../../docs/research/dynamo/overview.md)「Planner」）。借鉴：`min_gpu_budget == max_gpu_budget` 时总量固定、只在 P/D 间重新分配，就是这里的“动态 P:D”；滞后控制器对应它的快环（按实时指标调整）。差异：Planner 扩缩以 pod 为单位、KV 随实例走；这里 KV 权威在池，D→P 切换可以丢弃 HBM KV 由他处重读（E4）。
- **Splitwise** mixed pool（机器在 prompt/token 角色间移动）与 **DistServe** goodput 定义：本实验的“动态三态”与 goodput 指标照搬其口径。差异：它们是 GPU 真机 + 自建 DES，这里只有窗口级流体模型。
- **Evolving Infra**（arXiv 2611.12304，无公开代码）§3.1 图 3a 与 §5.2 / 附录 E.3 算法 E.3：统计判据控制器与丢失复用口径照此实现。差异：论文用在线拟合的迭代时间模型算 Θ，这里用流体容量；论文节点切换时在途请求原地跑完，这里各档按 E4 分别计。
- **vLLM-Ascend** `vllm_ascend/worker/worker.py::Worker.sleep` / `wake_up`（PR #89 核实）：sleep/wake 档的切换流程与 host 权重副本来自这里。差异：PR #89 的 8 卡示例形态（D DP8 TP1）放不下 V4.1-Flash，这里按单节点形态计。

### 局限

详见下文「6. 简化与局限」。最关键的三条：不排队、不出 TTFT/TPOT 分位（混部的 TPOT 尾部干扰只按均值 1/(1−f) 计，会高估混部）；decode 代价与切换耗时在 A3 上无实测；配比漂移场景是注入的。


### 5.1 PD 动态转换全量实验数据表与图表（由 `pd.run` 生成）

口径：BF16 KV 3200 B/token；HBM KV 296 GB/节点（gpu_memory_utilization 0.85）；14 节点 × 16 NPU；decode 每步 25 ms、TPOT SLO 50 ms、KV 填充 ≤ 90%；P 节点利用率 ≤ 80%；混部节点 prefill 占比 ≤ 50%；窗口 300 s；goodput = 过载窗口 ≤ 1% 的最大负载倍数 α（α=1 为参考负载，约 12 个节点的平均需求）。

**场景里带【注入】的，到达率包络或 trace 组合是人为设定的；会话内时间一律保持 trace 原值。**

### 1. 需求形态

| 场景 | 注入 | 平均需求（节点） | 峰值（节点） | 总量 CV | P 占比范围 | 闭式上界 s_max−s_min |
|---|---|---:|---:|---:|---|---:|
| S0：平稳：CC 会话 Poisson 到达（PR #90 方式，未注入） | 否 | 10.01 | 11.38 | 5.7% | 0.42–0.46 | 0.04 |
| S1：【注入】总量变化：CC 到达率按 24h 正弦，峰谷 2:1，配比不变 | 是 | 10.09 | 13.75 | 20.0% | 0.43–0.46 | 0.04 |
| S2：【注入】配比变化（强）：总需求≈恒定，CC 需求占比 50%±40% 按 24h 正弦，其余为 Qwen coder | 是 | 11.21 | 13.29 | 11.5% | 0.49–0.82 | 0.33 |
| S2m：【注入】配比变化（弱）：同上，CC 需求占比 50%±15% | 是 | 11.05 | 12.03 | 4.1% | 0.61–0.74 | 0.14 |
| S4：【注入】配比快速变化：同 S2 幅度，周期 2h | 是 | 11.09 | 15.06 | 22.1% | 0.54–0.78 | 0.24 |
| S5：【注入】配比阶跃：CC 到达率阶跃（P 占比目标 0.5→0.8，5 分钟斜坡，持续 4h 再跳回，24h 内 3 次），Qwen coder 按 CC 实际需求补齐，总需求≈恒定 | 是 | 12.00 | 12.35 | 1.2% | 0.56–0.79 | 0.22 |
| S3：【注入】总量 + 配比同时变化（S1 包络错相 6h 叠加 S2） | 是 | 11.14 | 14.46 | 18.7% | 0.48–0.83 | 0.35 |

每会话平均需求（节点·秒）：cc256k P 4.33 / D 5.41（P 占 44%）；qwen_coder P 0.0214 / D 0.00276（P 占 89%）

![pd_demand.png](results/pd/figures/pd_demand.png)

### 2. goodput：基线 vs 动态（切换零代价的理想上界）

| 场景 | 静态全混部 | 静态最优 P:D | 静态最优 P/D/混部 | 动态 P:D 理想 | 动态三态理想 | 动态 P:D 滞后一窗（逻辑切换+池） |
|---|---:|---:|---:|---:|---:|---:|
| S0 | 1.388（+14.6%） | 1.211 | 1.388（+14.6%） | 1.211（+0.0%） | 1.388（+14.6%） | 1.211（+0.0%） |
| S1 | 1.129（+15.3%） | 0.979 | 1.129（+15.3%） | 0.979（+0.0%） | 1.129（+15.3%） | 0.979（+0.0%） |
| S2 | 0.827（-2.8%） | 0.850 | 1.109（+30.4%） | 1.012（+19.0%） | 1.109（+30.4%） | 1.004（+18.0%） |
| S2m | 1.009（-2.8%） | 1.038 | 1.251（+20.5%） | 1.137（+9.5%） | 1.251（+20.5%） | 1.132（+9.1%） |
| S4 | 0.794（-11.9%） | 0.902 | 0.999（+10.8%） | 0.908（+0.7%） | 1.000（+10.9%） | 0.880（-2.4%） |
| S5 | 0.932（-2.4%） | 0.955 | 1.172（+22.7%） | 1.067（+11.7%） | 1.215（+27.2%） | 1.017（+6.5%） |
| S3 | 0.763（-2.8%） | 0.785 | 1.024（+30.5%） | 0.930（+18.6%） | 1.024（+30.6%） | 0.890（+13.5%） |

括号内为相对静态最优 P:D。静态最优组合（P, D, 混部 节点数）：S0 P:D=(6, 8)，三态=(0, 0, 14)；S1 P:D=(6, 8)，三态=(0, 0, 14)；S2 P:D=(9, 5)，三态=(8, 0, 6)；S2m P:D=(9, 5)，三态=(6, 0, 8)；S4 P:D=(10, 4)，三态=(6, 0, 8)；S5 P:D=(9, 5)，三态=(6, 0, 8)；S3 P:D=(9, 5)，三态=(8, 0, 6)。

![pd_goodput.png](results/pd/figures/pd_goodput.png)

### 3. 切换代价分档（动态 P:D）

| 档 | D→P 耗时 (s) | P→D 耗时 (s) | prefill 乘数 | S0 oracle / 滞后 | S1 oracle / 滞后 | S2 oracle / 滞后 | S2m oracle / 滞后 | S4 oracle / 滞后 | S5 oracle / 滞后 | S3 oracle / 滞后 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 同布局逻辑切换 + KVCM 池（丢弃后从池重读） | 2.2 | 2.0 | 1 | +0.0% / +0.0% | +0.0% / +0.0% | +19.0% / +18.0% | +9.5% / +9.1% | +0.7% / -2.4% | +11.7% / +6.5% | +18.6% / +13.5% |
| 同布局逻辑切换 + 无池点对点迁移（需引擎支持） | 2.7 | 2.0 | 1 | +0.0% / +0.0% | +0.0% / +0.0% | +19.0% / +18.0% | +9.5% / +9.1% | +0.7% / -2.4% | +11.7% / +6.5% | +18.6% / +13.5% |
| 同布局逻辑切换 + 无池快切（杀在途，被切节点 KV 全丢，按未命中重算） | 2.0 | 2.0 | 1 | +0.0% / +0.0% | +0.0% / +0.0% | +17.8% / +17.8% | +9.1% / +6.0% | +0.4% / -4.9% | +1.7% / -2.5% | +17.1% / +12.2% |
| 同布局逻辑切换 + 无池排空（等在途跑完） | 1439.3 | 2.0 | 1 | +0.0% / +0.0% | +0.0% / +0.0% | +16.8% / +16.1% | +9.1% / +7.5% | -0.3% / -5.0% | +10.0% / -0.4% | +17.8% / +13.5% |
| PR #89 sleep/wake + host H2D + KVCM 池（host 副本挤占池） | 32.2 | 32.0 | 按场景 | -6.8% / -6.8% | -6.2% / -6.2% | +13.7% / +12.4% | +3.7% / +3.6% | -5.5% / -5.5% | +5.1% / +0.2% | +14.0% / +10.1% |
| PR #89 sleep/wake + host H2D + 无池排空 | 1469.3 | 32.0 | 1 | +0.0% / +0.0% | +0.0% / +0.0% | +16.8% / +16.1% | +9.1% / +7.5% | -0.3% / -5.0% | +8.9% / -1.3% | +17.8% / +13.5% |

滞后控制器在其 goodput 处 24h 内的切换节点次数（逻辑+池档）：S0 0；S1 0；S2 5；S2m 4；S4 6；S5 15；S3 5。

表中为相对静态最优 P:D 的 goodput 变化。sleep/wake 档的 prefill 乘数来自 host 权重副本挤占 DRAM 池后命中下降（见 §4）。

动态三态（P/D/混部，oracle）各档：

| 档 | S0 | S1 | S2 | S2m | S4 | S5 | S3 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 同布局逻辑切换 + KVCM 池（丢弃后从池重读） | +14.6% | +15.3% | +30.4% | +20.5% | +10.9% | +26.0% | +30.6% |
| 同布局逻辑切换 + 无池点对点迁移（需引擎支持） | +14.6% | +15.3% | +30.4% | +20.5% | +10.9% | +26.0% | +30.6% |
| 同布局逻辑切换 + 无池快切（杀在途，被切节点 KV 全丢，按未命中重算） | +14.6% | +15.3% | +30.4% | +20.5% | +10.8% | +23.8% | +30.4% |
| 同布局逻辑切换 + 无池排空（等在途跑完） | +14.6% | +15.3% | +29.8% | +19.2% | +9.5% | +19.1% | +29.0% |
| PR #89 sleep/wake + host H2D + KVCM 池（host 副本挤占池） | +6.6% | +7.5% | +24.6% | +14.6% | +5.4% | +18.4% | +24.4% |
| PR #89 sleep/wake + host H2D + 无池排空 | +14.6% | +15.3% | +29.8% | +19.2% | +9.5% | +19.1% | +29.0% |

![pd_tiers.png](results/pd/figures/pd_tiers.png)

### 3a. S5 配比阶跃：每次阶跃后的过载（有池 vs 无池）

场景：【注入】配比阶跃：CC 到达率阶跃（P 占比目标 0.5→0.8，5 分钟斜坡，持续 4h 再跳回，24h 内 3 次），Qwen coder 按 CC 实际需求补齐，总需求≈恒定。实际 P 占比 0.56–0.79，总量 CV 1.2%。CC 会话长（中位约 1.8 小时），到达率阶跃后 CC 需求要逐步衰减/累积，P 占比实际约 45–60 分钟完成大部分变化，不是几分钟；Qwen 到达率按 CC 实际需求补齐（同一 seed 先单跑 CC 求需求），保证总需求≈恒定。

统计口径：所有策略在同一负载 α* = 0.95 × 理想动态 P:D goodput = 1.013 下比较；“过载窗口”= 该 5 分钟窗口平均需求超过可用节点；每格为“该阶跃到下一次阶跃之间的过载窗口数 / 首段连续过载分钟”。

| 策略 | 全天过载窗口 | 切换节点次数 | ↑2h | ↓6h | ↑10h | ↓14h | ↑18h | ↓22h |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 静态最优 P:D | 113 | 0 | 30 / 150 | 5 / 20 | 28 / 140 | 21 / 15 | 16 / 10 | 1 / 5 |
| 静态最优 P/D/混部 | 0 | 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| 逻辑+池 · oracle | 0 | 12 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| 逻辑+池 · 滞后一窗(1.05×余量) | 2 | 15 | 0 / 0 | 1 / 5 | 0 / 0 | 0 / 0 | 0 / 0 | 1 / 5 |
| 逻辑+池 · 滞后一窗·无余量 | 12 | 12 | 2 / 5 | 2 / 5 | 2 / 5 | 2 / 5 | 2 / 5 | 1 / 5 |
| 逻辑+池 · 统计判据·5分钟窗 | 3 | 17 | 0 / 0 | 2 / 5 | 0 / 0 | 0 / 0 | 0 / 0 | 1 / 5 |
| 逻辑+池 · 统计判据·10分钟窗 | 6 | 15 | 0 / 0 | 4 / 10 | 0 / 0 | 0 / 0 | 0 / 0 | 2 / 10 |
| 逻辑+点对点 · oracle | 0 | 12 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| 逻辑+点对点 · 滞后一窗(1.05×余量) | 2 | 15 | 0 / 0 | 1 / 5 | 0 / 0 | 0 / 0 | 0 / 0 | 1 / 5 |
| 逻辑+点对点 · 滞后一窗·无余量 | 12 | 12 | 2 / 5 | 2 / 5 | 2 / 5 | 2 / 5 | 2 / 5 | 1 / 5 |
| 逻辑+点对点 · 统计判据·5分钟窗 | 3 | 17 | 0 / 0 | 2 / 5 | 0 / 0 | 0 / 0 | 0 / 0 | 1 / 5 |
| 逻辑+点对点 · 统计判据·10分钟窗 | 6 | 15 | 0 / 0 | 4 / 10 | 0 / 0 | 0 / 0 | 0 / 0 | 2 / 10 |
| 逻辑+丢KV重算 · oracle | 6 | 12 | 0 / 0 | 2 / 5 | 0 / 0 | 2 / 5 | 0 / 0 | 1 / 5 |
| 逻辑+丢KV重算 · 滞后一窗(1.05×余量) | 12 | 15 | 1 / 5 | 5 / 10 | 0 / 0 | 2 / 5 | 0 / 0 | 3 / 10 |
| 逻辑+丢KV重算 · 滞后一窗·无余量 | 29 | 22 | 2 / 10 | 4 / 10 | 7 / 25 | 4 / 10 | 2 / 10 | 2 / 10 |
| 逻辑+丢KV重算 · 统计判据·5分钟窗 | 59 | 72 | 1 / 5 | 16 / 10 | 1 / 5 | 20 / 15 | 0 / 0 | 5 / 20 |
| 逻辑+丢KV重算 · 统计判据·10分钟窗 | 14 | 15 | 0 / 0 | 7 / 15 | 0 / 0 | 2 / 5 | 0 / 0 | 4 / 15 |
| 逻辑+排空 · oracle | 0 | 12 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| 逻辑+排空 · 滞后一窗(1.05×余量) | 14 | 15 | 3 / 15 | 3 / 10 | 4 / 20 | 0 / 0 | 3 / 15 | 1 / 5 |
| 逻辑+排空 · 滞后一窗·无余量 | 39 | 12 | 11 / 30 | 2 / 5 | 11 / 30 | 2 / 5 | 11 / 30 | 1 / 5 |
| 逻辑+排空 · 统计判据·5分钟窗 | 9 | 17 | 1 / 5 | 2 / 5 | 3 / 15 | 0 / 0 | 2 / 10 | 1 / 5 |
| 逻辑+排空 · 统计判据·10分钟窗 | 14 | 15 | 2 / 10 | 4 / 10 | 3 / 15 | 0 / 0 | 3 / 15 | 2 / 10 |
| sleep/wake+池 · oracle | 13 | 13 | 0 / 0 | 3 / 5 | 0 / 0 | 3 / 5 | 0 / 0 | 2 / 10 |
| sleep/wake+池 · 滞后一窗(1.05×余量) | 70 | 11 | 0 / 0 | 14 / 65 | 5 / 10 | 29 / 55 | 2 / 10 | 6 / 30 |
| sleep/wake+池 · 滞后一窗·无余量 | 27 | 15 | 3 / 5 | 5 / 10 | 1 / 5 | 5 / 5 | 2 / 5 | 3 / 15 |
| sleep/wake+池 · 统计判据·5分钟窗 | 21 | 17 | 0 / 0 | 5 / 10 | 1 / 5 | 6 / 10 | 0 / 0 | 2 / 10 |
| sleep/wake+池 · 统计判据·10分钟窗 | 31 | 15 | 3 / 5 | 7 / 10 | 1 / 5 | 8 / 15 | 0 / 0 | 4 / 20 |
| sleep/wake+排空 · oracle | 0 | 12 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| sleep/wake+排空 · 滞后一窗(1.05×余量) | 14 | 15 | 3 / 15 | 3 / 10 | 4 / 20 | 0 / 0 | 3 / 15 | 1 / 5 |
| sleep/wake+排空 · 滞后一窗·无余量 | 41 | 12 | 12 / 30 | 2 / 5 | 12 / 30 | 2 / 5 | 11 / 30 | 1 / 5 |
| sleep/wake+排空 · 统计判据·5分钟窗 | 9 | 17 | 1 / 5 | 2 / 5 | 3 / 15 | 0 / 0 | 2 / 10 | 1 / 5 |
| sleep/wake+排空 · 统计判据·10分钟窗 | 14 | 15 | 2 / 10 | 4 / 10 | 3 / 15 | 0 / 0 | 3 / 15 | 2 / 10 |
| 静态全混部 | 109 | 0 | 35 / 175 | 5 / 25 | 35 / 175 | 4 / 20 | 27 / 135 | 3 / 15 |

↑ = P 占比升高（D→P 方向切换，慢的那一侧）；↓ = 回落（P→D）。sleep/wake+池 档的过载里有一部分来自 host 权重副本挤占池导致的 prefill 增量（×1.04–1.18），不全是切换时延。统计判据控制器见 §3b，丢 KV 重算档见 §3c。

![pd_s5_timeline.png](results/pd/figures/pd_s5_timeline.png)

![pd_s5_steps.png](results/pd/figures/pd_s5_steps.png)

### 3b. 控制器对照：滞后一窗 vs 统计判据（Evolving Infra §5.2 / 算法 E.3）

统计判据：每个规划窗口（5 或 10 分钟，翻滚）结束时把窗口切成 60 s 切片，对每个 P 节点数 p ≠ 当前，逐片收益 g_i = Θ(p) − Θ(当前)，Θ = min(P 侧能力 / P 需求, D 侧能力 / D 需求)（论文式 (5) 的流体版）；均值 > 2 × 标准误（ḡ > 2σ/√m）才合格，取 ḡ 最大的切换；上一次切换未完成（排空/权重回填）或距其开始不足 120 s 则跳过本窗口。滞后一窗：只看上一窗需求 × 1.05，当前组合承不住才换。两者都只用过去的观测；oracle 已知未来。

**余量与公平性**：1.05× 这类乘性余量对统计判据不起作用——Θ(p; 1.05P, 1.05D) = Θ(p; P, D)/1.05，逐片收益、均值和标准误同比缩放，2σ 判据结果不变（已验证）。所以公平对照是把滞后一窗的余量也去掉（下表第 3 项“滞后·无余量”）。

goodput 相对静态最优 P:D（每格：oracle / 滞后 1.05× / 滞后·无余量 / 判据·5 分钟 / 判据·10 分钟）：

| 档 | S0 | S1 | S2 | S2m | S4 | S5 | S3 |
|---|---|---|---|---|---|---|---|
| 逻辑+池 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +19.0% / +18.0% / +11.0% / +19.0% / +19.0% | +9.5% / +9.1% / +9.1% / +9.1% / +9.1% | +0.7% / -2.4% / -0.1% / -2.7% / -3.4% | +11.7% / +6.5% / -0.2% / +6.0% / +3.0% | +18.6% / +13.5% / +11.0% / +17.8% / +16.3% |
| 逻辑+点对点 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +19.0% / +18.0% / +11.0% / +19.0% / +19.0% | +9.5% / +9.1% / +9.1% / +9.1% / +9.1% | +0.7% / -2.4% / -0.1% / -2.7% / -3.4% | +11.7% / +6.5% / -0.2% / +6.0% / +3.0% | +18.6% / +13.5% / +11.0% / +17.8% / +16.3% |
| 逻辑+丢KV重算 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% / +0.0% / +0.0% / -21.1% / +0.0% | +17.8% / +17.8% / +10.1% / +1.7% / +17.8% | +9.1% / +6.0% / -0.3% / -2.5% / -2.7% | +0.4% / -4.9% / -0.1% / -7.2% / -7.7% | +1.7% / -2.5% / -0.2% / -5.9% / -5.7% | +17.1% / +12.2% / +11.0% / +4.1% / +14.5% |
| 逻辑+排空 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +16.8% / +16.1% / +0.0% / +17.8% / +17.1% | +9.1% / +7.5% / +0.1% / +9.1% / +7.5% | -0.3% / -5.0% / -0.3% / -16.1% / -19.3% | +10.0% / -0.4% / -0.2% / +3.6% / +2.9% | +17.8% / +13.5% / +0.1% / +17.8% / +16.3% |
| sleep/wake+池 | -6.8% / -6.8% / -6.8% / -6.8% / -6.8% | -6.2% / -6.2% / -6.2% / -6.2% / -6.2% | +13.7% / +12.4% / +0.1% / +13.5% / +12.7% | +3.7% / +3.6% / -2.8% / +3.6% / +3.6% | -5.5% / -5.5% / -5.5% / -5.5% / -9.4% | +5.1% / +0.2% / -5.3% / +1.1% / -5.3% | +14.0% / +10.1% / +5.1% / +11.7% / +11.7% |
| sleep/wake+排空 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +16.8% / +16.1% / +0.0% / +17.5% / +17.1% | +9.1% / +7.5% / +0.1% / +9.1% / +7.5% | -0.3% / -5.0% / -0.3% / -16.7% / -19.3% | +8.9% / -1.3% / -0.2% / +3.6% / +2.4% | +17.8% / +13.5% / +0.1% / +17.8% / +16.3% |

共同负载 α_ref = 静态最优 P:D 的 goodput 下，24h 切换节点次数 / 过载窗口数（每格：oracle / 滞后 1.05× / 滞后·无余量 / 判据·5 / 判据·10）：

| 档 | S0 | S1 | S2 | S2m | S4 | S5 | S3 |
|---|---|---|---|---|---|---|---|
| 逻辑+池 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 | 2·0 / 2·0 / 2·2 / 8·0 / 6·0 | 4·0 / 10·3 / 4·4 / 52·4 / 50·17 | 4·0 / 10·0 / 4·4 / 17·0 / 15·1 | 2·0 / 2·0 / 2·2 / 12·0 / 10·0 |
| 逻辑+点对点 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 | 2·0 / 2·0 / 2·2 / 8·0 / 6·0 | 4·0 / 10·3 / 4·4 / 52·4 / 50·17 | 4·0 / 10·0 / 4·4 / 17·0 / 15·1 | 2·0 / 2·0 / 2·2 / 12·0 / 10·0 |
| 逻辑+丢KV重算 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 2·0 / 2·0 / 2·2 / 73·2 / 12·0 | 2·1 / 2·0 / 4·6 / 26·8 / 8·4 | 4·0 / 10·9 / 4·6 / 60·15 / 50·37 | 4·2 / 14·7 / 4·5 / 72·39 / 15·8 | 2·0 / 2·0 / 2·2 / 67·0 / 10·0 |
| 逻辑+排空 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 | 2·0 / 2·0 / 2·2 / 6·0 / 6·0 | 4·7 / 10·28 / 4·14 / 48·85 / 50·85 | 4·0 / 10·4 / 4·8 / 17·0 / 15·1 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 |
| sleep/wake+池 | 0·100 / 0·100 / 0·100 / 0·100 / 0·100 | 0·41 / 0·41 / 0·41 / 0·41 / 0·41 | 1·0 / 3·0 / 1·1 / 16·0 / 10·0 | 3·0 / 3·0 / 3·3 / 5·0 / 5·0 | 12·42 / 16·61 / 12·55 / 58·58 / 56·72 | 8·0 / 12·1 / 8·8 / 16·2 / 14·6 | 1·0 / 1·0 / 1·1 / 10·0 / 10·0 |
| sleep/wake+排空 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 0·2 / 0·2 / 0·2 / 0·2 / 0·2 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 | 2·0 / 2·0 / 2·2 / 6·0 / 6·0 | 4·7 / 10·28 / 4·14 / 48·85 / 50·85 | 4·0 / 10·4 / 4·8 / 17·0 / 15·1 | 2·0 / 2·0 / 2·2 / 10·0 / 10·0 |

格式“切换节点次数·过载窗口数”；静态最优 P:D 在 α_ref 下的过载窗口按定义 ≤ 1%（≤ 2–3 个窗口）。

结论（逻辑+池档）：S4 上判据仍比两种滞后都差（判据 -2.7% / -3.4%，滞后 1.05× -2.4%，无余量 -0.1%）；S5 上“判据更差”只相对带余量的滞后成立（判据 +6.0% / +3.0%，滞后 1.05× +6.5%，无余量 -0.2%）。余量对滞后控制器很关键：它让控制器在需求逼近上限前就切，相当于粗糙的前瞻；去掉后 S2 / S5 明显变差，S4（快漂移）反而因少切而变好。

![pd_controllers.png](results/pd/figures/pd_controllers.png)

### 3c. 无池快切·丢 KV 重算档（对照 Evolving Infra 图 3a）

做法：同布局逻辑切换，控制面 2 s 即切（D→P 直接杀在途 decode，P→D 等在途 prefill 排空），切换期间旧角色不保留；被切节点上的 KV 全部丢失，后续请求按未命中重算。每切一个节点的重算量 = E4“杀掉重算”的满载值（CC 6390 / Qwen 5647 NPU·s，按当窗两类 KV 占比加权）× 切换时刻 D 侧 KV 占用比例，在之后 5 分钟内摊进 prefill 需求（滞后控制器和判据都能看到这部分需求）。P→D 方向按同样数量计（P 节点 HBM 前缀缓存丢失），偏保守。

丢失复用 = 重算 NPU·s / 测量段内命中省下的 NPU·s（与论文 1 − h/h* 同义：h* 为无限共享缓存、无切换）；命中省下的 prefill 是实际 prefill 的 CC 22.7× / Qwen 1.37×。有池各档在本模型里丢失复用为 0（KV 留在池里，接收方重读）；论文实测 Evolving Infra 0.3%、Dynamo 5.1%、Arrow 55.5%（34 次原地切换/小时，9 节点）。

| 场景 | goodput：oracle / 滞后 / 判据·5 / 判据·10 | 对照 逻辑+池 滞后 | α_ref 下切换节点次数 | α_ref 下丢失复用 | 每切一个节点折合 1 小时复用 |
|---|---|---:|---|---|---:|
| S0 | +0.0% / +0.0% / +0.0% / +0.0% / +0.0% | +0.0% | 0 / 0 / 0 / 0 / 0 | 0.00% / 0.00% / 0.00% / 0.00% / 0.00% | ≤0.1% |
| S1 | +0.0% / +0.0% / +0.0% / -21.1% / +0.0% | +0.0% | 0 / 0 / 0 / 0 / 0 | 0.00% / 0.00% / 0.00% / 0.00% / 0.00% | ≤0.1% |
| S2 | +17.8% / +17.8% / +10.1% / +1.7% / +17.8% | +18.0% | 2 / 2 / 2 / 73 / 12 | 0.02% / 0.02% / 0.02% / 0.54% / 0.09% | ≤0.3% |
| S2m | +9.1% / +6.0% / -0.3% / -2.5% / -2.7% | +9.1% | 2 / 2 / 4 / 26 / 8 | 0.02% / 0.02% / 0.03% / 0.20% / 0.06% | ≤0.2% |
| S4 | +0.4% / -4.9% / -0.1% / -7.2% / -7.7% | -2.4% | 4 / 10 / 4 / 60 / 50 | 0.04% / 0.09% / 0.04% / 0.43% / 0.37% | ≤0.3% |
| S5 | +1.7% / -2.5% / -0.2% / -5.9% / -5.7% | +6.5% | 4 / 14 / 4 / 72 / 15 | 0.03% / 0.10% / 0.03% / 0.56% / 0.11% | ≤0.2% |
| S3 | +17.1% / +12.2% / +11.0% / +4.1% / +14.5% | +13.5% | 2 / 2 / 2 / 67 / 10 | 0.02% / 0.02% / 0.02% / 0.54% / 0.08% | ≤0.3% |

**oracle 与重算**：oracle 选组合时计入已排队的重算，并逐窗检查候选组合自身切换带来的重算（只落在切换后 5 分钟）；承不住时退回不计自身重算（接受一窗瞬态）。若只前瞻到切换完成（1 窗），oracle 会“踩点切”，重算突增正好落在没有余量的窗口，S2 上反而略低于带 1.05× 余量、提前切的滞后控制器（+17.1% vs +17.8%）；本档 oracle 因此前瞻 15 分钟（3 窗），S2 回到 +17.8%。有池各档前瞻加长无收益（S4 / S3 略降），保持原设。

- S1 判据·5 分钟 goodput -21.1% 而 α_ref 下切换 0 次：goodput 对负载非单调。扫描 α = 0.5–1.0 × α_ref：振荡（日切换 > 20 节点次）出现在 α = 0.49–0.80（189 节点次/天），过载超 1% 的是 α = 0.78–0.80；更高负载上判据不再切换，直到 α_ref 附近才过载。低负载时两侧余量都大，Θ 对配比更敏感，切换带来的重算又被当成 prefill 需求上涨，诱发来回切；二分法 goodput 取到了这段低负载的边界。

“每切一个节点折合 1 小时复用”= 满载节点的重算量 / α_ref 下每小时命中省下的 NPU·s（实际按占用比例缩小）。全天丢失复用很小，是因为本模型里每天只切几次到几十次；代价主要体现在切换后 5 分钟的 prefill 突增（见 goodput 列）。

![pd_lost_reuse.png](results/pd/figures/pd_lost_reuse.png)

### 4. E4：一次 D→P 切换的代价（P95，满载 D 节点快照）

| trace | 节点 KV (GB) | 在途条数 | 无池·排空 (s) | 无池·点对点迁移 (s) | 无池·杀掉重算 (NPU·s) | KVCM 池·刷尾页 (s) | KVCM 池·接收方重读 (节点·s) | 单请求重读停顿 P95 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| cc256k | 267 | 693 | 1439 | 0.70 | 6390 | 0.0007 | 0.21 | 9.8 |
| qwen_coder | 266 | 11932 | 871 | 0.70 | 5647 | 0.0115 | 0.21 | 0.7 |

host 权重副本（510 GB/节点）从 DRAM 池扣除后的 prefill 乘数（读 PR #90 MRC，KVCM 现实 hook）：
- cc256k：池 1× → 0.49×，prefill 占用 144.8 → 171.5 NPU（×1.185）
- qwen_coder：池 1× → 0.49×，prefill 占用 114.6 → 119.3 NPU（×1.041）

![pd_switch_cost.png](results/pd/figures/pd_switch_cost.png)

### 5. 敏感性（S2 / S4，相对同一变体下的静态最优 P:D）

| 场景 | 变体 | 静态最优 P:D（α） | 静态全混部 | 静态最优 P/D/混部 | 动态·逻辑+池 | 动态·逻辑+排空 | 动态·sleep/wake+池 |
|---|---|---:|---:|---:|---:|---:|---:|
| S2 | 基准 | 0.850 | -2.8% | +30.4% | +18.0% | +16.1% | +12.4% |
| S2 | HBM KV 360 GB/节点 | 0.945 | -12.5% | +21.1% | +10.0% | +10.0% | +4.3% |
| S2 | decode 每步 12.5 ms | 1.039 | +19.3% | +23.3% | +9.1% | +9.1% | +3.5% |
| S2 | decode 每步 37.5 ms | 0.756 | -45.3% | +14.8% | +17.6% | +8.9% | +13.1% |
| S2 | sleep/wake 权重 10 s | 0.850 | -2.8% | +30.4% | +18.0% | +16.1% | +12.4% |
| S2 | sleep/wake 权重 120 s | 0.850 | -2.8% | +30.4% | +18.0% | +16.1% | +12.4% |
| S2 | sleep/wake 权重 600 s | 0.850 | -2.8% | +30.4% | +18.0% | +16.1% | +12.3% |
| S4 | 基准 | 0.902 | -11.9% | +10.8% | -2.4% | -5.0% | -5.5% |
| S4 | HBM KV 360 GB/节点 | 0.908 | -12.5% | +14.3% | +0.1% | -0.0% | -5.3% |
| S4 | decode 每步 12.5 ms | 0.999 | +19.3% | +21.7% | +0.1% | -0.0% | -4.5% |
| S4 | decode 每步 37.5 ms | 0.753 | -47.3% | +12.2% | +1.1% | -3.5% | -2.7% |
| S4 | sleep/wake 权重 10 s | 0.902 | -11.9% | +10.8% | -2.4% | -5.0% | -5.5% |
| S4 | sleep/wake 权重 120 s | 0.902 | -11.9% | +10.8% | -2.4% | -5.0% | -5.5% |
| S4 | sleep/wake 权重 600 s | 0.902 | -11.9% | +10.8% | -2.4% | -5.0% | -7.5% |

动态均为滞后一窗控制器。排空耗时随 decode 每步耗时同比缩放；E4 快照未随 HBM 变体重抽。

### 6. 简化与局限

- 流体模型只看窗口平均（5 分钟），不排队，不出 TTFT/TPOT 分位；“过载窗口”代表该窗口平均需求超过可用节点，窗口内的突发与尾延迟没算。
- decode 按 HBM 容量约束建模（KV 占用 ≤ 296 GB × 90%），每步耗时 25 ms 是 roofline 假设；混部节点 TPOT = t_step/(1−f)，均为假设，A3 无实测。
- 命中率取 trace 的无限容量上限 h*，各配置相同（HBM 前缀缓存与 decode KV 争用 HBM 的效应未建模）；只有 sleep/wake + 池档按 PR #90 MRC 计入池收缩。
- goodput 用二分法求，默认对负载单调；丢 KV 重算档配判据时不单调（见 §3c），表中取的是二分到的边界（偏保守）。
- 切换：oracle 已知未来需求，按切换耗时前瞻（组合要承得住切换完成前的需求峰值；丢 KV 档前瞻 15 分钟）；滞后控制器看上一窗需求 × 1.05。切换期间新角色不可用，排空档旧角色保留 50%。
- E4 是满载 D 节点的静态快照，不含接收方 HBM 余量与网络争用；点对点迁移和池重读都按 16 NPU 链路带宽线性叠加（乐观）。
- 无池档的命中率沿用有池口径（实际无池时命中更低，对无池偏乐观）；只有“丢 KV 重算”档计入切换造成的复用丢失，排空/点对点迁移档不计（论文里 Dynamo 也丢 5.1%）。
- 丢 KV 重算档：重算量取 E4 满载快照 × 切换时刻 D 侧占用比例，摊在 5 分钟内（摊得更久则突增更小）；P→D 方向按同量计。
- 统计判据控制器用流体 Θ 代替论文的迭代时间模型（无在线拟合误差），规划窗口翻滚、只做 P:D；冷却按“上一次切换未完成或开始不足 120 s 则跳过本窗口”实现。
- Codex trace 时间线是合成的，未纳入；Qwen coder 会话很短，作为 prefill 偏重的一极用于配比注入。

---

## 6. 增益三：数据局部性保障与网卡争用（DES E1–E5 与压力网格）

回答“共享池里块放在哪个节点、要不要做热点复制，KVCM 能不能因此比扁平共享池更快”。对应 Project 文档《KVCM 池化的近远端、冷热与争用》§4 的三项最小扩展与五组对照。代码 [`kvcm_sim/locality.py`](kvcm_sim/locality.py)（`LocSim`，继承主线 `Sim`，命中口径不变）、[`kvcm_sim/locality_run.py`](kvcm_sim/locality_run.py)；全部表格见下文，图在 `results/figures/locality/`，参数见 [§3](#3-全量参数与假设溯源表) 第 6 节。基线全部是 BF16 3,200 B/token、HBM 296 GB/实例。

```bash
cd kvcm/sim
PYTHONPATH=. python3 -m kvcm_sim.locality_run --trace cc256k --jobs 2   # codex / qwen_coder 同理
PYTHONPATH=. python3 -m kvcm_sim.locality_run --trace zipf --jobs 2     # 合成倾斜度扫描
PYTHONPATH=. python3 -m kvcm_sim.locality_report                         # 图 + results/locality.md
```

单 trace 在 4 核机器上约 1–2 小时；`--only E1,E2` 只跑部分实验，`--alphas` 只跑部分 α，已有结果自动跳过。

### 方法

- **三项扩展**：①池块有所在节点（`hash` 按页键条带到 14 节点 = 扁平池；`local` 写到写入请求所在节点）；②计入 TTFT 的池读时间是 `max(0, τ − W)`，W 为 prefill 排队（不重叠时读在拿到算力后才开始，W 不掩盖）；③每节点带宽按 `B/(1+在途流数)` 共享：跨机读占源节点出口与读者节点入口（一个请求从多个源并行读，入口只算一条流、总量受入口带宽约束），本机读占本机 H2D 拷贝引擎。副本作为独立条目占池容量、参与池 LRU。
- **排队**：在主线回放上加离散事件 prefill 队列，每实例 16 槽，槽占用 = A3 计算时长 + 未掩盖读时间。TTFT 分位来自这个队列，与主线 summary 的无排队 TTFT 不可直接比较。
- **两种 A3 传输**：FabricMem（本机 86、跨机 78 GB/s）与 RoCE（本机 47、跨机 23.8 GB/s），D8a §9.1。
- **五组对照**：E1 成本模型（扁平 / 拓扑 / 拓扑+争用 × 读是否与排队重叠）；E2 放置与副本（写本机、Mooncake 式被动副本、TokenLake 式热点复制、KVCM 热页定向副本 + 预测 TTFT 路由）；E3 合成 Zipf 共享长文档负载的倾斜度扫描；E4 路由（主线规则 / 最短队列 / 预测 TTFT）；E5 跨机代价对 bytes/token 的敏感度（BF16 3,200 vs FP4 890）。

### 结论

**一句话：池内的近远端放置和热点复制，在三条真实 trace 和合成倾斜负载上都没有可测的 TTFT 收益；KVCM 相对扁平共享池的收益来自命中率（主线 MRC 的工作区间）和排队感知路由，不来自局部性。**

1. **池读本身太小，近远差异被淹没（E1、E5）**。标称 14 TB 池下，读池的请求占 1%（Codex）、4%（Claude Code）、10%（Qwen coder），大部分前缀在 HBM 命中，池只补最后一段。未掩盖的池读时间均值 ≤ 0.6 ms（Claude Code + RoCE，最差），占 TTFT ≤ 0.2%；扁平 / 拓扑 / 拓扑 + 争用三种成本模型下，读池请求 TTFT P95 都是 2.17 s（Claude Code）、0.60 s（Codex）、0.39 s（Qwen coder），差异 < 1%。最忙节点出口利用率 ≤ 1.5%。按输入长度分桶，跨机比本机多出的时间在 RoCE + BF16、128K–256K 最长的桶里也只有均值 0.6 ms、P95 7.5 ms；换成 FP4 再小一个量级。
2. **写本机放置能提高本机字节占比，但不改变 TTFT（E2）**。Claude Code 本机字节 7% → 12%，Qwen coder 7% → 17%，TTFT 均值与 P95 变化 0.0%。cache-aware 路由下续轮请求多数回到 HBM 命中的实例，真正需要池补的那段并不集中在写入节点。
3. **被动副本（Mooncake 式“拉取留存”）有害（E2）**。副本挤占池容量：Claude Code 14 TB 池里副本占 28%，命中率 95.52% → 95.18%，读池请求 TTFT P95 +18%，均值 +27%，prefill 占用 137.9 → 147.6 NPU；Qwen coder 副本占 11%，命中率 −0.24 pt；Codex 副本占 18%，无收益。
4. **热点复制（TokenLake 式 + D8a 目标副本数）从未触发（E2、E3）**。按 `r = ceil(λ_p · τ_req / ρ)` 算，池读时长是毫秒级，即便合成 Zipf α = 0.6–1.4 的共享长文档负载，`λ·τ` 也远小于 ρ = 0.5，所以副本数始终为 1。E3 里扁平池与 KVCM + 局部性的读池请求 TTFT P95：FabricMem 下差 ≤ 0.5%，RoCE 下 0.131 → 0.125 s（−4.5%，约 6 ms），最忙出口利用率 ≤ 3.8%。
5. **“KVCM + 局部性”组合的收益来自预测 TTFT 路由（E2、E4）**。Claude Code 14 TB 池下，这个组合把 TTFT 均值从 0.510 s 降到 0.378 s（−26%）；但 E4 里扁平共享池只换成预测 TTFT 路由就得到全部请求 P95 2.005 → 1.096 s、均值 0.510 → 0.360 s，最短队列路由也有 2.005 → 1.558 s。也就是说，起作用的是“路由看排队”，与池块放在哪个节点无关。Qwen coder 与 Codex 本来不排队（排队 P95 = 0），路由换了也没变化；Codex 的“读池请求 P95”在预测 TTFT 路由下变差 74%，是选择效应（路由不再偏向 HBM 命中实例，读池的人群换成了更长的请求），全部请求 P95 不变（0.675 s）。
6. **Claude Code 3.5 TB 池（过载）下 KVCM + 预测 TTFT 路由不稳定**：现实 hook 版本命中率 91.56% → 89.79%，prefill 占用 251.9 → 303.2 NPU，TTFT 均值翻倍；理想 hook 版本命中率 91.97%、占用 241.3 NPU，仍比扁平池好。过载区路由不能只看预测 TTFT，还要保住前缀亲和。

**对 KVCM 设计的含义**：在这组参数（BF16、HBM 296 GB/实例、A3 两种传输）下，池可以按哈希条带化、单副本、不做局部性放置；把复杂度放在会话感知的保留 / 驱逐（命中率）和路由侧的排队感知上。只有当池读量大幅上升（HBM 远小于工作集、或长文档被大量并发首读）时才需要重新评估，届时出口利用率是先行指标。

### 参考实现

- **Evolving Infra**（arXiv 2611.12304）附录 E.3：远端读的 TTFT 代价是 `max(0, τ(x) − W)`，排队时间能掩盖传输。直接用作计入 TTFT 的读时间；差异：它只给公式，这里用 DES 排队真实算出 W，并对比“读不与排队重叠”（SGLang HiCache / vLLM connector 的默认加载时机）。
- **NetKV**（arXiv 2606.03910）：`B_eff = B·(1−c)/(1+n_inflight)`。借鉴为每节点出口 / 入口 / H2D 的争用模型（c 取 0）；差异：NetKV 是 GPU 集群，这里套 A3 FabricMem / RoCE 带宽。
- **Mooncake Store** `mooncake-store/include/replica.h::ReplicateConfig`（`prefer_alloc_in_same_node`、`replica_num`），见 [`docs/research/mooncake/kv-store.md`](../../docs/research/mooncake/kv-store.md)。`local` 放置对标 `prefer_alloc_in_same_node`，“被动副本”对标论文里持有者过载时拉取留存；预测 TTFT 路由对标 Mooncake Conductor（见同文「Conductor」节）。差异：Mooncake Store 是对象级、无前缀语义，副本数是写入时静态配置；KVCM 按会话与前缀热度动态决定。
- **TokenLake**：热段复制 + power-of-two 选副本。`hash+hot` 变体与读副本两选一直接照搬；差异：TokenLake 面向高并发共享前缀，副本主动推送，这里只在热度满足 D8a 目标副本数时才触发。
- **D8a §6.5** `r_target = ceil(λ_p / (μ_p ρ))`（`../design/D8a-scheduling-algorithms.md`）：热点复制的副本数按 Little 定律算。本仿真按这个公式触发复制，结果是真实 trace 上几乎从不触发（读池时长是毫秒级，`λ·τ` 远小于 ρ）。

### 局限

1. **时间膨胀切片是近似**：1/32 切片下计算时长 ×32、每节点带宽 ÷32，让在途流数与槽占用按 Little 定律与全规模一致；但会话内请求间隔没有放大，突发更密，排队偏保守。
2. **Claude Code 3.5 TB 池过载**：prefill 需求 > 224 NPU，DES 队列不收敛（P95 数百秒），该行只看命中率与相对排序，不看 TTFT 绝对值；KVCM + 预测 TTFT 路由在这一档不稳定（命中率反而下降）。
3. **带宽按每节点一条路径**：没有把 16 NPU 的多链路聚合进来（会进一步降低争用）；FabricMem 取跨机下限 78 GB/s。
4. **池→HBM 预取、PD 间 KV 传输不在模型内**：只建模“请求到达时从池读前缀”。
5. **合成 Zipf 负载是假设**：文档总量 ≈ 2× 集群 HBM、0.6× 池，用来造出“热文档落池被并发读”的最坏情形；真实 trace 没有这种共享长文档。

### 压力敏感性与 KVCM 增益区间【注入】（方法与核心结论）

回答两件事：①局部性、热点复制、被动副本从哪一点开始有收益；②KVCM 相对共享池 LRU 在哪个区间有增益、增益来自保留还是局部性 / 路由。全部场景为人为注入，trace 数据集不改；参数见 [§3](#3-全量参数与假设溯源表) 第 7 节，表格见下文「KVCM 增益区间」「压力敏感性」两节，图在 `results/figures/locality/stress/`。

```bash
cd kvcm/sim
LOC_H=21600,7200 PYTHONPATH=. python3 -m kvcm_sim.locality_run --grid --trace cc256k --jobs 2     # 增益网格
LOC_H=21600,7200 PYTHONPATH=. python3 -m kvcm_sim.locality_run --stress --trace cc256k --jobs 2   # 压力点
PYTHONPATH=. python3 -m kvcm_sim.locality_report
```

**口径与裁剪（截止时间约束）**：回放窗口 6 h（前 2 h 预热，主线 10 h / 3 h），切片 1/32；只跑 RoCE；链路改用守容量的 FCFS 排队模型（§6 的 `contend` 在饱和时会超容量）；负载放大 = 提高会话到达率（等价于复制会话，会话内复用不变，没有压缩 trace 时间）；Zipf 冷热重扫只保留 α = 0.6 的 2 个压力点；最坏组合只做 1 个；单因素去掉背景 30% 与 KV ×4。

#### 增益区间结论

**增益区间存在，但几乎全部来自“保留”且只有理想 hook 拿得到；局部性本身不贡献增益。**

1. **理想 hook（保留 / 驱逐按真实未来复用）**：Claude Code 在所有格子 prefill NPU 都省 ≥ 5%：标称池 1× 负载省 8.1%（命中 +0.37 pt），负载 1.5–2× 省 13–14%，池 7 TB 省 14–20%（7 TB × 2× 最大，−19.9%），池 3.5 TB 省 10–16%。Qwen coder 只在池偏小时达标：池 3.5 TB 省 7.4–13.7%（命中 +3.7 ~ +7.4 pt），池 7 TB 且负载 ≥ 1.5× 省 5.9–7.6%；标称 14 TB 池省 < 4%。**增益随“池相对工作集变小”与负载上升而变大**，与 HBM 大小无关：HBM 降到 1/2、1/4 时命中率与 NPU 完全不变（池把 HBM 漏掉的全部接住），变的只是读池时间。
2. **现实 hook（只靠会话停顿期保活 + 零引用优先）拿不到这部分增益**：所有格子命中率比共享池 LRU 低 0.0–0.9 pt（Qwen 3.5 TB 池例外，+0.3 ~ +0.45 pt、NPU 省 < 1%），NPU 多用 0–8.5%。现实 hook 与理想 hook 的差距就是“预测未来复用”的价值。
3. **TTFT P95 的大幅下降来自路由，不来自 KVCM 或局部性**：负载 ≥ 1.5× 时系统排队（共享池 P95 50–560 s），预测 TTFT 路由把 P95 降 60–99%；但“共享池 + 同样的路由”对照拿到几乎相同的收益（例如 CC 标称池 1.5×：KVCM + 局部性 −87%，共享池 + 路由 −97%）。负载 1× 时，局部性 / 路由增量 P95 在 Qwen 为 0–1%，CC 为 +10% ~ +35%，同样被“共享池 + 路由”覆盖（标称池 +18% vs +21%）。
4. **过载区（共享池 prefill 需求 > 224 NPU：CC 池 3.5 TB ≥ 1.5×、7 TB ≥ 1.5×、14 TB 2×；Qwen 2×）**：TTFT 不收敛，只看 NPU；理想 hook 在这里省 10–20%，足以把部分格子拉回容量以内（CC 7 TB 1.5×：244 → 208 NPU）。现实 hook + 预测 TTFT 路由在小池下会破坏前缀亲和、命中率反降 1.4–2.0 pt（CC 3.5 TB），路由在过载区要保住亲和。

#### 压力敏感性结论

**任何单因素压力下，局部性、热点复制和被动副本都没有收益。只有当跨机读池需求超过网卡剩余容量时，局部性才开始有用；本次扫描里只有最坏组合达到这个条件。即便如此，起作用的也是“路由知道数据在哪”，不是放置或副本本身。**

1. **单因素（跨机带宽 1/4、1/10，背景流量 50%、70%，KV 传输 ×8）**：在前缀亲和路由下，读池请求只占 3.3%（Claude Code）和 10.5%（Qwen coder）。未掩盖读时间分别 ≤ 10 ms 和 ≤ 0.6 ms，池读额外占用的出口 ≤ 11%。所有变体的 TTFT P95 变化都 < 2%。Claude Code 上 KVCM + 局部性的 P95 是 1.15 s，扁平池是 1.41 s，但这个差距在基线就已存在，来自路由的负载均衡，与压力无关。
2. **起效点（最坏组合 = HBM 1/4 + KV ×8 + 跨机带宽 1/10 + 背景 70%）**：读池请求升到 28–32%，最忙出口负载（需求/容量）达到 158–758%。扁平池、写本机、被动副本、热点复制和 KVCM（哈希放置）全部失稳：Claude Code 的 P95 在 4.2×10⁴ 到 1.4×10⁵ s，Qwen coder 在 5.2×10³ 到 2.0×10⁴ s。KVCM + 局部性仍稳定（P95 分别 1.56 s 和 0.57 s，未掩盖读 37 ms 和 0.7 ms），因为路由把请求送到池块所在节点，读走本机 H2D，不占网卡。单因素点与最坏组合之间没有二分出精确拐点（截止时间裁剪）。
3. **消融：TTFT 路由不计数据位置**：放置、副本和命中率都与 KVCM + 局部性相同，但请求不跟着数据走，读池请求升到 81%（Claude Code）和 53%（Qwen coder）。Claude Code 在跨机带宽 1/4 时 P95 就升到 15.7 s；在带宽 1/10、背景 70%、KV ×8 下分别是 508 s、322 s、319 s。Qwen coder 只在最坏组合失稳（2.31×10³ s）。基线下两者 P95 相同（1.16 s 对 1.15 s），所以无压力时路由收益来自负载均衡加命中，有压力时来自局部性。“写本机”放置如果不配位置感知路由，反而制造跨机读。
4. **热点复制（TokenLake 式）**：单因素下从不触发（0 GB/s）。只在最坏组合触发（Claude Code 190 GB/s，Qwen coder 20 GB/s，Zipf 500 GB/s），而且让结果更差：P95 是扁平池的 2–3 倍，因为复制流量挤在同一条已饱和的网卡上。副本占池 28–65%，命中率降 0.8–1.4 pt。
5. **被动副本（Mooncake 式）**：单因素下始终是净成本。Claude Code 上副本占池 24.9%，命中率 −0.27 pt，NPU 从 116.8 升到 123.6，P95 +16%。最坏组合下 P95 比扁平池低约 40%，但仍然失稳。
6. **合成 Zipf α = 0.6 在压力下**：跨机带宽 1/10 时，扁平池 P95 0.222 s，KVCM + 局部性 0.125 s（−44%），热点复制仍不触发。最坏组合下扁平池 P95 1.9×10⁵ s，KVCM + 局部性 0.247 s。
7. **口径提醒**：本机读走 H2D、不占网卡，这是模型假设。Claude Code 最坏组合的消融格没跑完（截止时间），该格在表中留空。


### 6.1 池局部性 E1–E5、增益区间网格与压力敏感性全量数据表（由 `kvcm_sim.locality_report` 生成）

口径：共享 DRAM 池的块有所在节点；池→HBM 读本机走 H2D、跨机走 FabricMem 或 RoCE；“拓扑+争用”下每节点出口按 `B/(1+在途流数)` 共享；计入 TTFT 的读时间为 `max(0, τ − W)`（W = prefill 排队）；副本占池容量。TTFT 来自离散事件仿真（每实例 16 个 prefill 槽），与主线 summary 的无排队 TTFT 不可直接比较。

### E1 成本模型：扁平 vs 拓扑 vs 争用（扁平共享池，标称 14 TB）

| trace | 传输 | 成本模型 | 读与排队 | 读池请求占比 | 本机字节占比 | 未掩盖读 均值 (ms) | 未掩盖读占 TTFT | TTFT 均值 (s) | TTFT P95 (s) | 读池请求 TTFT P95 (s) | 最忙出口利用率 |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Claude Code | FabricMem | 扁平（一律跨机带宽、无争用） | 不重叠 | 3.9% | 0% | 0.2 | 0.03% | 0.510 | 2.005 | 2.172 | 0.0% |
| Claude Code | FabricMem | 扁平（一律跨机带宽、无争用） | 重叠 | 3.9% | 0% | 0.1 | 0.03% | 0.510 | 2.003 | 2.172 | 0.0% |
| Claude Code | FabricMem | 拓扑（分本机/跨机） | 不重叠 | 3.9% | 7% | 0.2 | 0.03% | 0.510 | 2.004 | 2.172 | 0.4% |
| Claude Code | FabricMem | 拓扑（分本机/跨机） | 重叠 | 3.9% | 7% | 0.1 | 0.03% | 0.510 | 2.003 | 2.172 | 0.4% |
| Claude Code | FabricMem | 拓扑 + 网卡争用 | 不重叠 | 3.9% | 7% | 0.2 | 0.03% | 0.510 | 2.004 | 2.172 | 0.4% |
| Claude Code | FabricMem | 拓扑 + 网卡争用 | 重叠 | 3.9% | 7% | 0.1 | 0.03% | 0.510 | 2.003 | 2.172 | 0.4% |
| Claude Code | RoCE | 扁平（一律跨机带宽、无争用） | 不重叠 | 3.9% | 0% | 0.6 | 0.11% | 0.511 | 2.010 | 2.172 | 0.0% |
| Claude Code | RoCE | 扁平（一律跨机带宽、无争用） | 重叠 | 3.9% | 0% | 0.5 | 0.09% | 0.510 | 2.004 | 2.172 | 0.0% |
| Claude Code | RoCE | 拓扑（分本机/跨机） | 不重叠 | 3.9% | 7% | 0.5 | 0.10% | 0.511 | 2.010 | 2.172 | 1.5% |
| Claude Code | RoCE | 拓扑（分本机/跨机） | 重叠 | 3.9% | 7% | 0.4 | 0.08% | 0.510 | 2.004 | 2.172 | 1.5% |
| Claude Code | RoCE | 拓扑 + 网卡争用 | 不重叠 | 3.9% | 7% | 0.5 | 0.11% | 0.511 | 2.010 | 2.172 | 1.5% |
| Claude Code | RoCE | 拓扑 + 网卡争用 | 重叠 | 3.9% | 7% | 0.4 | 0.09% | 0.510 | 2.004 | 2.172 | 1.5% |
| Codex | FabricMem | 扁平（一律跨机带宽、无争用） | 不重叠 | 1.1% | 0% | 0.0 | 0.01% | 0.208 | 0.675 | 0.600 | 0.0% |
| Codex | FabricMem | 扁平（一律跨机带宽、无争用） | 重叠 | 1.1% | 0% | 0.0 | 0.01% | 0.208 | 0.675 | 0.600 | 0.0% |
| Codex | FabricMem | 拓扑（分本机/跨机） | 不重叠 | 1.1% | 7% | 0.0 | 0.01% | 0.208 | 0.675 | 0.600 | 0.1% |
| Codex | FabricMem | 拓扑（分本机/跨机） | 重叠 | 1.1% | 7% | 0.0 | 0.01% | 0.208 | 0.675 | 0.600 | 0.1% |
| Codex | FabricMem | 拓扑 + 网卡争用 | 不重叠 | 1.1% | 7% | 0.0 | 0.01% | 0.208 | 0.675 | 0.601 | 0.1% |
| Codex | FabricMem | 拓扑 + 网卡争用 | 重叠 | 1.1% | 7% | 0.0 | 0.01% | 0.208 | 0.675 | 0.601 | 0.1% |
| Codex | RoCE | 扁平（一律跨机带宽、无争用） | 不重叠 | 1.1% | 0% | 0.1 | 0.05% | 0.208 | 0.675 | 0.606 | 0.0% |
| Codex | RoCE | 扁平（一律跨机带宽、无争用） | 重叠 | 1.1% | 0% | 0.1 | 0.05% | 0.208 | 0.675 | 0.606 | 0.0% |
| Codex | RoCE | 拓扑（分本机/跨机） | 不重叠 | 1.1% | 7% | 0.1 | 0.04% | 0.208 | 0.675 | 0.605 | 0.4% |
| Codex | RoCE | 拓扑（分本机/跨机） | 重叠 | 1.1% | 7% | 0.1 | 0.04% | 0.208 | 0.675 | 0.605 | 0.4% |
| Codex | RoCE | 拓扑 + 网卡争用 | 不重叠 | 1.1% | 7% | 0.1 | 0.05% | 0.208 | 0.675 | 0.607 | 0.4% |
| Codex | RoCE | 拓扑 + 网卡争用 | 重叠 | 1.1% | 7% | 0.1 | 0.05% | 0.208 | 0.675 | 0.606 | 0.4% |
| Qwen coder | FabricMem | 扁平（一律跨机带宽、无争用） | 不重叠 | 10.5% | 0% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.0% |
| Qwen coder | FabricMem | 扁平（一律跨机带宽、无争用） | 重叠 | 10.5% | 0% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.0% |
| Qwen coder | FabricMem | 拓扑（分本机/跨机） | 不重叠 | 10.5% | 7% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.1% |
| Qwen coder | FabricMem | 拓扑（分本机/跨机） | 重叠 | 10.5% | 7% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.1% |
| Qwen coder | FabricMem | 拓扑 + 网卡争用 | 不重叠 | 10.5% | 7% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.1% |
| Qwen coder | FabricMem | 拓扑 + 网卡争用 | 重叠 | 10.5% | 7% | 0.0 | 0.01% | 0.155 | 0.564 | 0.394 | 0.1% |
| Qwen coder | RoCE | 扁平（一律跨机带宽、无争用） | 不重叠 | 10.5% | 0% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.0% |
| Qwen coder | RoCE | 扁平（一律跨机带宽、无争用） | 重叠 | 10.5% | 0% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.0% |
| Qwen coder | RoCE | 拓扑（分本机/跨机） | 不重叠 | 10.5% | 7% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.2% |
| Qwen coder | RoCE | 拓扑（分本机/跨机） | 重叠 | 10.5% | 7% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.2% |
| Qwen coder | RoCE | 拓扑 + 网卡争用 | 不重叠 | 10.5% | 7% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.2% |
| Qwen coder | RoCE | 拓扑 + 网卡争用 | 重叠 | 10.5% | 7% | 0.0 | 0.03% | 0.155 | 0.564 | 0.394 | 0.2% |

### E2 放置与副本（拓扑 + 网卡争用，读不与排队重叠）

相对扁平共享池的变化：ΔP95 为读池请求 TTFT P95 的相对变化；负数 = 更好。

#### Claude Code

| 传输 · 池 | 变体 | 命中率 | 本机字节占比 | 副本占池 | 读池请求 TTFT P95 (s) | ΔP95 vs 扁平 | TTFT 均值 (s) | Δ均值 vs 扁平 | 出口 max/mean | 最忙出口利用率 | prefill 占用 NPU |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| FabricMem · 14 TB | 扁平共享池（哈希条带、单副本） | 95.52% | 7% | 0.0% | 2.172 | +0.0% | 0.510 | +0.0% | 1.03 | 0.4% | 137.9 |
| FabricMem · 14 TB | + 写本机放置 | 95.52% | 12% | 0.0% | 2.172 | +0.0% | 0.510 | +0.0% | 1.22 | 0.5% | 137.9 |
| FabricMem · 14 TB | + 写本机 + 被动副本（Mooncake） | 95.18% | 21% | 28.1% | 2.559 | +17.8% | 0.649 | +27.2% | 1.21 | 0.4% | 147.6 |
| FabricMem · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 95.52% | 7% | 0.0% | 2.172 | +0.0% | 0.510 | +0.0% | 1.03 | 0.4% | 137.9 |
| FabricMem · 14 TB | KVCM（现实 hook，哈希放置） | 95.28% | 7% | 0.0% | 2.273 | +4.6% | 0.607 | +19.0% | 1.03 | 0.4% | 144.8 |
| FabricMem · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.28% | 44% | 0.0% | 1.160 | -46.6% | 0.378 | -25.8% | 1.57 | 1.0% | 144.8 |
| FabricMem · 14 TB | KVCM 理想 hook + 局部性 | 96.01% | 64% | 0.0% | 1.334 | -38.6% | 0.323 | -36.7% | 1.31 | 0.4% | 123.5 |
| RoCE · 14 TB | 扁平共享池（哈希条带、单副本） | 95.52% | 7% | 0.0% | 2.172 | +0.0% | 0.511 | +0.0% | 1.03 | 1.5% | 137.9 |
| RoCE · 14 TB | + 写本机放置 | 95.52% | 12% | 0.0% | 2.172 | +0.0% | 0.511 | -0.0% | 1.22 | 1.7% | 137.9 |
| RoCE · 14 TB | + 写本机 + 被动副本（Mooncake） | 95.18% | 21% | 28.1% | 2.577 | +18.6% | 0.650 | +27.2% | 1.22 | 1.4% | 147.6 |
| RoCE · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 95.52% | 7% | 0.0% | 2.172 | +0.0% | 0.511 | +0.0% | 1.03 | 1.5% | 137.9 |
| RoCE · 14 TB | KVCM（现实 hook，哈希放置） | 95.28% | 7% | 0.0% | 2.289 | +5.4% | 0.609 | +19.1% | 1.03 | 1.4% | 144.8 |
| RoCE · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.28% | 50% | 0.0% | 1.187 | -45.3% | 0.379 | -25.8% | 1.61 | 2.5% | 144.8 |
| RoCE · 14 TB | KVCM 理想 hook + 局部性 | 96.01% | 69% | 0.0% | 1.355 | -37.6% | 0.323 | -36.8% | 1.40 | 1.1% | 123.5 |
| RoCE · 3.5 TB | 扁平共享池（哈希条带、单副本） | 91.56% | 7% | 0.0% | 190.206 | +0.0% | 56.827 | +0.0% | 1.02 | 0.1% | 251.9 |
| RoCE · 3.5 TB | + 写本机放置 | 91.56% | 21% | 0.0% | 190.202 | -0.0% | 56.827 | -0.0% | 1.25 | 0.1% | 251.9 |
| RoCE · 3.5 TB | + 写本机 + 被动副本（Mooncake） | 91.54% | 19% | 0.9% | 192.251 | +1.1% | 57.288 | +0.8% | 1.20 | 0.1% | 252.3 |
| RoCE · 3.5 TB | 哈希 + 热点复制两选一（TokenLake） | 91.56% | 7% | 0.0% | 190.206 | +0.0% | 56.827 | +0.0% | 1.02 | 0.1% | 251.9 |
| RoCE · 3.5 TB | KVCM（现实 hook，哈希放置） | 91.60% | 7% | 0.0% | 185.202 | -2.6% | 55.492 | -2.3% | 1.02 | 0.1% | 250.9 |
| RoCE · 3.5 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 89.79% | 13% | 0.0% | 278.473 | +46.4% | 120.499 | +112.0% | 1.03 | 11.7% | 303.2 |
| RoCE · 3.5 TB | KVCM 理想 hook + 局部性 | 91.97% | 15% | 0.0% | 105.317 | -44.6% | 40.598 | -28.6% | 1.07 | 10.4% | 241.3 |

#### Codex

| 传输 · 池 | 变体 | 命中率 | 本机字节占比 | 副本占池 | 读池请求 TTFT P95 (s) | ΔP95 vs 扁平 | TTFT 均值 (s) | Δ均值 vs 扁平 | 出口 max/mean | 最忙出口利用率 | prefill 占用 NPU |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| FabricMem · 14 TB | 扁平共享池（哈希条带、单副本） | 96.54% | 7% | 0.0% | 0.601 | +0.0% | 0.208 | +0.0% | 1.03 | 0.1% | 112.0 |
| FabricMem · 14 TB | + 写本机放置 | 96.54% | 2% | 0.0% | 0.602 | +0.0% | 0.208 | +0.0% | 1.24 | 0.1% | 112.0 |
| FabricMem · 14 TB | + 写本机 + 被动副本（Mooncake） | 96.54% | 2% | 18.0% | 0.602 | +0.0% | 0.208 | +0.0% | 1.23 | 0.1% | 112.0 |
| FabricMem · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 96.54% | 7% | 0.0% | 0.601 | +0.0% | 0.208 | +0.0% | 1.03 | 0.1% | 112.0 |
| FabricMem · 14 TB | KVCM（现实 hook，哈希放置） | 96.54% | 7% | 0.0% | 0.601 | +0.0% | 0.208 | +0.0% | 1.03 | 0.1% | 112.0 |
| FabricMem · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.54% | 12% | 0.0% | 1.048 | +74.3% | 0.206 | -0.6% | 1.96 | 0.2% | 112.0 |
| FabricMem · 14 TB | KVCM 理想 hook + 局部性 | 96.54% | 12% | 0.0% | 1.048 | +74.3% | 0.206 | -0.6% | 1.96 | 0.2% | 112.0 |
| RoCE · 14 TB | 扁平共享池（哈希条带、单副本） | 96.54% | 7% | 0.0% | 0.607 | +0.0% | 0.208 | +0.0% | 1.03 | 0.4% | 112.0 |
| RoCE · 14 TB | + 写本机放置 | 96.54% | 2% | 0.0% | 0.607 | +0.0% | 0.208 | +0.0% | 1.24 | 0.5% | 112.0 |
| RoCE · 14 TB | + 写本机 + 被动副本（Mooncake） | 96.54% | 2% | 18.0% | 0.607 | +0.0% | 0.208 | +0.0% | 1.23 | 0.5% | 112.0 |
| RoCE · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 96.54% | 7% | 0.0% | 0.607 | +0.0% | 0.208 | +0.0% | 1.03 | 0.4% | 112.0 |
| RoCE · 14 TB | KVCM（现实 hook，哈希放置） | 96.54% | 7% | 0.0% | 0.607 | +0.0% | 0.208 | +0.0% | 1.03 | 0.4% | 112.0 |
| RoCE · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.54% | 12% | 0.0% | 1.078 | +77.7% | 0.206 | -0.7% | 1.64 | 0.4% | 112.0 |
| RoCE · 14 TB | KVCM 理想 hook + 局部性 | 96.54% | 12% | 0.0% | 1.078 | +77.7% | 0.206 | -0.7% | 1.64 | 0.4% | 112.0 |
| RoCE · 3.5 TB | 扁平共享池（哈希条带、单副本） | 96.49% | 7% | 0.0% | 0.618 | +0.0% | 0.210 | +0.0% | 1.04 | 0.4% | 113.2 |
| RoCE · 3.5 TB | + 写本机放置 | 96.49% | 1% | 0.0% | 0.619 | +0.1% | 0.210 | +0.0% | 1.22 | 0.4% | 113.2 |
| RoCE · 3.5 TB | + 写本机 + 被动副本（Mooncake） | 96.48% | 1% | 5.6% | 0.615 | -0.6% | 0.211 | +0.2% | 1.21 | 0.4% | 113.4 |
| RoCE · 3.5 TB | 哈希 + 热点复制两选一（TokenLake） | 96.49% | 7% | 0.0% | 0.618 | +0.0% | 0.210 | +0.0% | 1.04 | 0.4% | 113.2 |
| RoCE · 3.5 TB | KVCM（现实 hook，哈希放置） | 96.49% | 7% | 0.0% | 0.616 | -0.3% | 0.210 | +0.0% | 1.04 | 0.4% | 113.2 |
| RoCE · 3.5 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.49% | 7% | 0.0% | 1.049 | +69.6% | 0.209 | -0.7% | 2.01 | 0.5% | 113.2 |
| RoCE · 3.5 TB | KVCM 理想 hook + 局部性 | 96.54% | 12% | 0.0% | 1.078 | +74.4% | 0.206 | -1.8% | 1.64 | 0.4% | 112.0 |

#### Qwen coder

| 传输 · 池 | 变体 | 命中率 | 本机字节占比 | 副本占池 | 读池请求 TTFT P95 (s) | ΔP95 vs 扁平 | TTFT 均值 (s) | Δ均值 vs 扁平 | 出口 max/mean | 最忙出口利用率 | prefill 占用 NPU |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| FabricMem · 14 TB | 扁平共享池（哈希条带、单副本） | 70.48% | 7% | 0.0% | 0.394 | +0.0% | 0.155 | +0.0% | 1.04 | 0.1% | 113.0 |
| FabricMem · 14 TB | + 写本机放置 | 70.48% | 17% | 0.0% | 0.394 | +0.0% | 0.155 | +0.0% | 1.45 | 0.1% | 113.0 |
| FabricMem · 14 TB | + 写本机 + 被动副本（Mooncake） | 70.24% | 23% | 11.2% | 0.398 | +1.1% | 0.156 | +0.6% | 1.37 | 0.1% | 113.6 |
| FabricMem · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 70.48% | 7% | 0.0% | 0.394 | +0.0% | 0.155 | +0.0% | 1.04 | 0.1% | 113.0 |
| FabricMem · 14 TB | KVCM（现实 hook，哈希放置） | 69.85% | 7% | 0.0% | 0.388 | -1.5% | 0.157 | +1.5% | 1.04 | 0.1% | 114.6 |
| FabricMem · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 69.85% | 89% | 0.0% | 0.381 | -3.2% | 0.156 | +0.7% | 3.48 | 0.0% | 114.6 |
| FabricMem · 14 TB | KVCM 理想 hook + 局部性 | 70.83% | 91% | 0.0% | 0.382 | -3.1% | 0.152 | -1.5% | 4.43 | 0.0% | 112.1 |
| RoCE · 14 TB | 扁平共享池（哈希条带、单副本） | 70.48% | 7% | 0.0% | 0.394 | +0.0% | 0.155 | +0.0% | 1.04 | 0.2% | 113.0 |
| RoCE · 14 TB | + 写本机放置 | 70.48% | 17% | 0.0% | 0.394 | +0.0% | 0.155 | -0.0% | 1.45 | 0.3% | 113.0 |
| RoCE · 14 TB | + 写本机 + 被动副本（Mooncake） | 70.24% | 23% | 11.2% | 0.399 | +1.1% | 0.156 | +0.6% | 1.37 | 0.2% | 113.6 |
| RoCE · 14 TB | 哈希 + 热点复制两选一（TokenLake） | 70.48% | 7% | 0.0% | 0.394 | +0.0% | 0.155 | +0.0% | 1.04 | 0.2% | 113.0 |
| RoCE · 14 TB | KVCM（现实 hook，哈希放置） | 69.85% | 7% | 0.0% | 0.389 | -1.4% | 0.157 | +1.5% | 1.04 | 0.2% | 114.6 |
| RoCE · 14 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 69.85% | 89% | 0.0% | 0.377 | -4.3% | 0.156 | +0.7% | 3.91 | 0.1% | 114.6 |
| RoCE · 14 TB | KVCM 理想 hook + 局部性 | 70.83% | 92% | 0.0% | 0.381 | -3.3% | 0.152 | -1.5% | 3.45 | 0.1% | 112.1 |
| RoCE · 3.5 TB | 扁平共享池（哈希条带、单副本） | 64.82% | 7% | 0.0% | 0.344 | +0.0% | 0.177 | +0.0% | 1.06 | 0.0% | 127.4 |
| RoCE · 3.5 TB | + 写本机放置 | 64.82% | 16% | 0.0% | 0.344 | -0.1% | 0.177 | -0.0% | 10.59 | 0.0% | 127.4 |
| RoCE · 3.5 TB | + 写本机 + 被动副本（Mooncake） | 64.81% | 16% | 0.2% | 0.344 | -0.0% | 0.177 | +0.0% | 10.78 | 0.0% | 127.4 |
| RoCE · 3.5 TB | 哈希 + 热点复制两选一（TokenLake） | 64.82% | 7% | 0.0% | 0.344 | +0.0% | 0.177 | +0.0% | 1.06 | 0.0% | 127.4 |
| RoCE · 3.5 TB | KVCM（现实 hook，哈希放置） | 65.12% | 7% | 0.0% | 0.211 | -38.6% | 0.176 | -0.7% | 1.07 | 0.0% | 126.6 |
| RoCE · 3.5 TB | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 64.98% | 28% | 0.0% | 0.204 | -40.6% | 0.173 | -2.5% | 3.09 | 0.1% | 127.0 |
| RoCE · 3.5 TB | KVCM 理想 hook + 局部性 | 68.49% | 84% | 0.0% | 0.282 | -18.1% | 0.160 | -9.4% | 3.24 | 0.1% | 118.1 |

### E3 倾斜度扫描（合成共享长文档负载，标称池）

| α | 传输 | 变体 | 命中率 | 读池请求占比 | 读池请求 TTFT P95 (s) | ΔP95 vs 扁平 | 出口 max/mean | 最忙出口利用率 | 副本占池 |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| 0.6 | FabricMem | 扁平共享池（哈希条带、单副本） | 96.81% | 16.6% | 0.124 | +0.0% | 1.01 | 1.2% | 0.0% |
| 0.6 | FabricMem | 哈希 + 热点复制两选一（TokenLake） | 96.81% | 16.6% | 0.124 | +0.0% | 1.01 | 1.2% | 0.0% |
| 0.6 | FabricMem | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.81% | 12.3% | 0.124 | -0.5% | 1.37 | 0.0% | 0.0% |
| 0.6 | RoCE | 扁平共享池（哈希条带、单副本） | 96.81% | 16.6% | 0.131 | +0.0% | 1.01 | 3.8% | 0.0% |
| 0.6 | RoCE | 哈希 + 热点复制两选一（TokenLake） | 96.81% | 16.6% | 0.131 | +0.0% | 1.01 | 3.8% | 0.0% |
| 0.6 | RoCE | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.81% | 12.2% | 0.125 | -4.5% | 1.31 | 0.1% | 0.0% |
| 0.8 | FabricMem | 扁平共享池（哈希条带、单副本） | 96.82% | 10.9% | 0.124 | +0.0% | 1.01 | 0.8% | 0.0% |
| 0.8 | FabricMem | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 10.9% | 0.124 | +0.0% | 1.01 | 0.8% | 0.0% |
| 0.8 | FabricMem | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.82% | 7.6% | 0.124 | -0.4% | 1.41 | 0.0% | 0.0% |
| 0.8 | RoCE | 扁平共享池（哈希条带、单副本） | 96.82% | 10.9% | 0.131 | +0.0% | 1.01 | 2.5% | 0.0% |
| 0.8 | RoCE | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 10.9% | 0.131 | +0.0% | 1.01 | 2.5% | 0.0% |
| 0.8 | RoCE | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.82% | 7.5% | 0.125 | -4.6% | 1.26 | 0.1% | 0.0% |
| 1.0 | FabricMem | 扁平共享池（哈希条带、单副本） | 96.82% | 5.5% | 0.124 | +0.0% | 1.02 | 0.4% | 0.0% |
| 1.0 | FabricMem | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 5.5% | 0.124 | +0.0% | 1.02 | 0.4% | 0.0% |
| 1.0 | FabricMem | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.82% | 3.9% | 0.124 | -0.4% | 1.33 | 0.0% | 0.0% |
| 1.0 | RoCE | 扁平共享池（哈希条带、单副本） | 96.82% | 5.5% | 0.128 | +0.0% | 1.02 | 1.3% | 0.0% |
| 1.0 | RoCE | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 5.5% | 0.128 | +0.0% | 1.02 | 1.3% | 0.0% |
| 1.0 | RoCE | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.82% | 3.8% | 0.125 | -2.3% | 1.32 | 0.0% | 0.0% |
| 1.2 | FabricMem | 扁平共享池（哈希条带、单副本） | 96.82% | 1.9% | 0.124 | +0.0% | 1.02 | 0.1% | 0.0% |
| 1.2 | FabricMem | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 1.9% | 0.124 | +0.0% | 1.02 | 0.1% | 0.0% |
| 1.2 | FabricMem | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.83% | 1.5% | 0.124 | -0.2% | 1.31 | 0.0% | 0.0% |
| 1.2 | RoCE | 扁平共享池（哈希条带、单副本） | 96.82% | 1.9% | 0.127 | +0.0% | 1.02 | 0.5% | 0.0% |
| 1.2 | RoCE | 哈希 + 热点复制两选一（TokenLake） | 96.82% | 1.9% | 0.127 | +0.0% | 1.02 | 0.5% | 0.0% |
| 1.2 | RoCE | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.83% | 1.5% | 0.125 | -1.8% | 1.89 | 0.0% | 0.0% |
| 1.4 | FabricMem | 扁平共享池（哈希条带、单副本） | 96.83% | 0.7% | 0.124 | +0.0% | 1.03 | 0.0% | 0.0% |
| 1.4 | FabricMem | 哈希 + 热点复制两选一（TokenLake） | 96.83% | 0.7% | 0.124 | +0.0% | 1.03 | 0.0% | 0.0% |
| 1.4 | FabricMem | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.83% | 0.9% | 0.124 | -0.1% | 4.65 | 0.0% | 0.0% |
| 1.4 | RoCE | 扁平共享池（哈希条带、单副本） | 96.83% | 0.7% | 0.127 | +0.0% | 1.03 | 0.1% | 0.0% |
| 1.4 | RoCE | 哈希 + 热点复制两选一（TokenLake） | 96.83% | 0.7% | 0.127 | +0.0% | 1.03 | 0.1% | 0.0% |
| 1.4 | RoCE | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 96.83% | 0.8% | 0.125 | -1.7% | 4.54 | 0.0% | 0.0% |

### E4 路由（写本机放置，标称池，拓扑 + 争用）

| trace | 传输 | 路由 | 命中率 | lost reuse | 本机字节占比 | TTFT 均值 (s) | TTFT P95 (s) | 排队 P95 (s) |
|---|---|---|---:|---:|---:|---:|---:|---:|
| Claude Code | FabricMem | + 写本机放置 | 95.52% | 0.75% | 12% | 0.510 | 2.005 | 0.955 |
| Claude Code | FabricMem | 写本机 + 最短队列路由 | 95.52% | 0.75% | 6% | 0.431 | 1.558 | 0.407 |
| Claude Code | FabricMem | 写本机 + 预测 TTFT 路由 | 95.52% | 0.75% | 50% | 0.360 | 1.096 | 0.000 |
| Claude Code | RoCE | + 写本机放置 | 95.52% | 0.75% | 12% | 0.511 | 2.010 | 0.960 |
| Claude Code | RoCE | 写本机 + 最短队列路由 | 95.52% | 0.75% | 6% | 0.490 | 1.874 | 0.748 |
| Claude Code | RoCE | 写本机 + 预测 TTFT 路由 | 95.52% | 0.75% | 56% | 0.361 | 1.098 | 0.000 |
| Codex | FabricMem | + 写本机放置 | 96.54% | 0.00% | 2% | 0.208 | 0.675 | 0.000 |
| Codex | FabricMem | 写本机 + 最短队列路由 | 96.54% | 0.00% | 7% | 0.208 | 0.675 | 0.000 |
| Codex | FabricMem | 写本机 + 预测 TTFT 路由 | 96.54% | 0.00% | 12% | 0.206 | 0.675 | 0.000 |
| Codex | RoCE | + 写本机放置 | 96.54% | 0.00% | 2% | 0.208 | 0.675 | 0.000 |
| Codex | RoCE | 写本机 + 最短队列路由 | 96.54% | 0.00% | 7% | 0.215 | 0.677 | 0.000 |
| Codex | RoCE | 写本机 + 预测 TTFT 路由 | 96.54% | 0.00% | 12% | 0.206 | 0.675 | 0.000 |
| Qwen coder | FabricMem | + 写本机放置 | 70.48% | 0.69% | 17% | 0.155 | 0.564 | 0.000 |
| Qwen coder | FabricMem | 写本机 + 最短队列路由 | 70.48% | 0.69% | 5% | 0.154 | 0.563 | 0.000 |
| Qwen coder | FabricMem | 写本机 + 预测 TTFT 路由 | 70.48% | 0.69% | 90% | 0.154 | 0.562 | 0.000 |
| Qwen coder | RoCE | + 写本机放置 | 70.48% | 0.69% | 17% | 0.155 | 0.564 | 0.000 |
| Qwen coder | RoCE | 写本机 + 最短队列路由 | 70.48% | 0.69% | 5% | 0.154 | 0.563 | 0.000 |
| Qwen coder | RoCE | 写本机 + 预测 TTFT 路由 | 70.48% | 0.69% | 92% | 0.154 | 0.562 | 0.000 |

### E5 跨机代价敏感度（扁平共享池，拓扑无争用）

额外 TTFT = 跨机读字节 × (1/B_跨机 − 1/B_本机)，即同一请求的池读若全在本机能省下的时间。

| trace | 传输 | KV 口径 | 输入长度 | 请求数 | 额外 TTFT 均值 (ms) | P95 (ms) | 该桶 TTFT 均值 (s) |
|---|---|---|---|---:|---:|---:|---:|
| Claude Code | FabricMem | BF16 3,200 B | 0K–32K | 44872 | 0.00 | 0.00 | 0.413 |
| Claude Code | FabricMem | BF16 3,200 B | 32K–64K | 69434 | 0.00 | 0.00 | 0.518 |
| Claude Code | FabricMem | BF16 3,200 B | 64K–128K | 95291 | 0.01 | 0.00 | 0.542 |
| Claude Code | FabricMem | BF16 3,200 B | 128K–256K | 92058 | 0.03 | 0.43 | 0.518 |
| Claude Code | FabricMem | FP4 890 B | 0K–32K | 44872 | 0.00 | 0.00 | 0.318 |
| Claude Code | FabricMem | FP4 890 B | 32K–64K | 69434 | 0.00 | 0.00 | 0.397 |
| Claude Code | FabricMem | FP4 890 B | 64K–128K | 95291 | 0.00 | 0.00 | 0.410 |
| Claude Code | FabricMem | FP4 890 B | 128K–256K | 92058 | 0.00 | 0.00 | 0.316 |
| Claude Code | RoCE | BF16 3,200 B | 0K–32K | 44872 | 0.02 | 0.00 | 0.414 |
| Claude Code | RoCE | BF16 3,200 B | 32K–64K | 69434 | 0.05 | 0.00 | 0.519 |
| Claude Code | RoCE | BF16 3,200 B | 64K–128K | 95291 | 0.20 | 0.00 | 0.544 |
| Claude Code | RoCE | BF16 3,200 B | 128K–256K | 92058 | 0.59 | 7.48 | 0.519 |
| Claude Code | RoCE | FP4 890 B | 0K–32K | 44872 | 0.00 | 0.00 | 0.318 |
| Claude Code | RoCE | FP4 890 B | 32K–64K | 69434 | 0.01 | 0.00 | 0.397 |
| Claude Code | RoCE | FP4 890 B | 64K–128K | 95291 | 0.01 | 0.00 | 0.410 |
| Claude Code | RoCE | FP4 890 B | 128K–256K | 92058 | 0.04 | 0.00 | 0.316 |
| Codex | FabricMem | BF16 3,200 B | 0K–32K | 66397 | 0.00 | 0.00 | 0.373 |
| Codex | FabricMem | BF16 3,200 B | 32K–64K | 157509 | 0.00 | 0.00 | 0.195 |
| Codex | FabricMem | BF16 3,200 B | 64K–128K | 178032 | 0.00 | 0.00 | 0.161 |
| Codex | FabricMem | BF16 3,200 B | 128K–256K | 25272 | 0.01 | 0.00 | 0.180 |
| Codex | FabricMem | BF16 3,200 B | 256K–∞ | 440 | 0.01 | 0.00 | 0.120 |
| Codex | FabricMem | FP4 890 B | 0K–32K | 66397 | 0.00 | 0.00 | 0.372 |
| Codex | FabricMem | FP4 890 B | 32K–64K | 157509 | 0.00 | 0.00 | 0.195 |
| Codex | FabricMem | FP4 890 B | 64K–128K | 178032 | 0.00 | 0.00 | 0.161 |
| Codex | FabricMem | FP4 890 B | 128K–256K | 25272 | 0.00 | 0.00 | 0.180 |
| Codex | FabricMem | FP4 890 B | 256K–∞ | 440 | 0.00 | 0.00 | 0.120 |
| Codex | RoCE | BF16 3,200 B | 0K–32K | 66397 | 0.01 | 0.00 | 0.373 |
| Codex | RoCE | BF16 3,200 B | 32K–64K | 157509 | 0.03 | 0.00 | 0.196 |
| Codex | RoCE | BF16 3,200 B | 64K–128K | 178032 | 0.06 | 0.00 | 0.161 |
| Codex | RoCE | BF16 3,200 B | 128K–256K | 25272 | 0.12 | 0.00 | 0.180 |
| Codex | RoCE | BF16 3,200 B | 256K–∞ | 440 | 0.19 | 0.00 | 0.121 |
| Codex | RoCE | FP4 890 B | 0K–32K | 66397 | 0.00 | 0.00 | 0.372 |
| Codex | RoCE | FP4 890 B | 32K–64K | 157509 | 0.01 | 0.00 | 0.195 |
| Codex | RoCE | FP4 890 B | 64K–128K | 178032 | 0.02 | 0.00 | 0.161 |
| Codex | RoCE | FP4 890 B | 128K–256K | 25272 | 0.03 | 0.00 | 0.180 |
| Codex | RoCE | FP4 890 B | 256K–∞ | 440 | 0.06 | 0.00 | 0.121 |
| Qwen coder | FabricMem | BF16 3,200 B | 0K–32K | 579362 | 0.00 | 0.01 | 0.155 |
| Qwen coder | FabricMem | FP4 890 B | 0K–32K | 579362 | 0.00 | 0.00 | 0.152 |
| Qwen coder | RoCE | BF16 3,200 B | 0K–32K | 579362 | 0.02 | 0.10 | 0.155 |
| Qwen coder | RoCE | FP4 890 B | 0K–32K | 579362 | 0.00 | 0.00 | 0.152 |

### 图

![e1_cost_model](results/figures/locality/e1_cost_model.png)
![e2_placement_replication](results/figures/locality/e2_placement_replication.png)
![e3_skew_scan](results/figures/locality/e3_skew_scan.png)
![e4_routing](results/figures/locality/e4_routing.png)
![e5_cross_node_sensitivity](results/figures/locality/e5_cross_node_sensitivity.png)

### KVCM 增益区间【注入】（负载 × 池 / HBM）

【注入】全部压力点与网格都是人为设定；trace 数据集不改。切片 1/32、回放窗口 6 h（前 2 h 预热，主线为 10 h / 3 h），RoCE，链路 FCFS 排队模型。 负载放大用**提高会话到达率**实现（回放器本来就是从 trace 会话模板有放回抽样、加盐隔离，等价于复制会话）：会话内请求间隔与复用距离不变，变化的是并发会话数，即同时争 HBM / 池容量的工作集变大。没有压缩 trace 时间（那会缩短会话内停顿、人为提高会话内复用）。

增益 = 相对共享池 LRU（哈希条带、单副本、主线路由）的下降比例；正数 = KVCM 更好。“保留”= KVCM（哈希放置、主线路由）相对共享池，只有保留 / 驱逐策略不同；“+局部性”= 再加写本机 + 热页定向副本 + 预测 TTFT 路由；“局部性/路由增量”= 两者之差。达标：NPU ≥ 5% 或 P95 ≥ 10%（共享池基线 prefill 需求 > 224 NPU 时视为过载，只看 NPU）。

#### Claude Code

| 池 / HBM | 负载 | 共享池 命中率 | 共享池 NPU | 共享池 P95 (s) | hook | 保留：Δ命中 (pt) | 保留：NPU 省 | 保留：TTFT 均值 | 保留：P95 | +局部性：Δ命中 | +局部性：NPU 省 | +局部性：TTFT 均值 | +局部性：P95 | 局部性/路由增量 P95 | 对照：共享池 + TTFT 路由 P95 | 达标 / 来源 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 池 3.5 TB | 1× | 92.49% | 199.2 | 35.3 | 现实 hook | +0.02 | +0.2% | -2% | -3% | -1.90 | -24.6% | -104% | -84% | -81% | -77% | 否 |
| 池 3.5 TB | 1× | 92.49% | 199.2 | 35.3 | 理想 hook | +1.23 | +15.5% | +42% | +41% | +0.30 | +3.3% | +52% | +56% | +15% | -77% | 是 · 保留 |
| 池 3.5 TB | 1.5× | 88.64% | 441.5（过载） | 564 | 现实 hook | +0.06 | +0.4% | -5% | -4% | -1.44 | -12.5% | -10% | -0% | +3% | +1% | 否 |
| 池 3.5 TB | 1.5× | 88.64% | 441.5（过载） | 564 | 理想 hook | +1.95 | +16.2% | +0% | +3% | +0.43 | +3.0% | +24% | +27% | +23% | +1% | 是 · 保留 |
| 池 3.5 TB | 2× | 86.28% | 697.4（过载） | 1.2e+03 | 现实 hook | +0.05 | +0.3% | -3% | -3% | -1.71 | -12.3% | -6% | -2% | +1% | +0% | 否 |
| 池 3.5 TB | 2× | 86.28% | 697.4（过载） | 1.2e+03 | 理想 hook | +1.51 | +10.4% | -1% | -0% | -0.51 | -4.1% | +8% | +10% | +10% | +0% | 是 · 保留 |
| 池 7 TB | 1× | 94.90% | 137.5 | 2.7 | 现实 hook | -0.28 | -5.2% | -33% | -43% | -0.29 | -5.4% | +36% | +51% | +94% | +53% | 是 · 路由（共享池加同样路由也能拿到） |
| 池 7 TB | 1× | 94.90% | 137.5 | 2.7 | 理想 hook | +0.76 | +14.1% | +39% | +47% | +0.76 | +14.1% | +48% | +58% | +11% | +53% | 是 · 保留 |
| 池 7 TB | 1.5× | 93.84% | 244.1（过载） | 217 | 现实 hook | -0.04 | -0.7% | -3% | -3% | -0.04 | -0.7% | +78% | +72% | +75% | +74% | 否 |
| 池 7 TB | 1.5× | 93.84% | 244.1（过载） | 217 | 理想 hook | +0.96 | +14.6% | +52% | +41% | +0.96 | +14.6% | +96% | +95% | +53% | +74% | 是 · 保留 |
| 池 7 TB | 2× | 90.73% | 476.2（过载） | 865 | 现实 hook | -0.16 | -1.8% | -3% | -2% | -0.16 | -1.9% | +43% | +40% | +42% | +42% | 否 |
| 池 7 TB | 2× | 90.73% | 476.2（过载） | 865 | 理想 hook | +1.95 | +19.9% | +26% | +26% | +1.94 | +19.9% | +66% | +63% | +37% | +42% | 是 · 保留 |
| 标称：池 14 TB · HBM 296 GB | 1× | 95.72% | 116.8 | 1.41 | 现实 hook | -0.17 | -3.8% | -9% | -9% | -0.17 | -3.8% | +9% | +18% | +28% | +21% | 是 · 路由（共享池加同样路由也能拿到） |
| 标称：池 14 TB · HBM 296 GB | 1× | 95.72% | 116.8 | 1.41 | 理想 hook | +0.37 | +8.1% | +14% | +15% | +0.37 | +8.1% | +20% | +25% | +10% | +21% | 是 · 保留 |
| 标称：池 14 TB · HBM 296 GB | 1.5× | 95.28% | 190.2 | 85 | 现实 hook | -0.43 | -8.5% | -62% | -46% | -0.43 | -8.5% | +90% | +87% | +133% | +97% | 是 · 路由（共享池加同样路由也能拿到） |
| 标称：池 14 TB · HBM 296 GB | 1.5× | 95.28% | 190.2 | 85 | 理想 hook | +0.65 | +13.1% | +62% | +54% | +0.65 | +13.1% | +99% | +99% | +44% | +97% | 是 · 保留 |
| 标称：池 14 TB · HBM 296 GB | 2× | 94.80% | 273.3（过载） | 319 | 现实 hook | -0.33 | -5.9% | -25% | -17% | -0.33 | -5.9% | +63% | +58% | +75% | +67% | 否 |
| 标称：池 14 TB · HBM 296 GB | 2× | 94.80% | 273.3（过载） | 319 | 理想 hook | +0.78 | +14.2% | +41% | +35% | +0.78 | +14.2% | +91% | +87% | +52% | +67% | 是 · 保留 |
| HBM 1/2（148 GB） | 1× | 95.72% | 116.8 | 1.43 | 现实 hook | -0.17 | -3.8% | -12% | -15% | -0.17 | -3.8% | +13% | +20% | +35% | +22% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/2（148 GB） | 1× | 95.72% | 116.8 | 1.43 | 理想 hook | +0.37 | +8.1% | +15% | +17% | +0.37 | +8.1% | +23% | +26% | +10% | +22% | 是 · 保留 |
| HBM 1/2（148 GB） | 1.5× | 95.28% | 190.2 | 123 | 现实 hook | -0.43 | -8.5% | -52% | -40% | -0.43 | -8.5% | +94% | +91% | +130% | +98% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/2（148 GB） | 1.5× | 95.28% | 190.2 | 123 | 理想 hook | +0.65 | +13.1% | +50% | +46% | +0.65 | +13.1% | +99% | +99% | +53% | +98% | 是 · 保留 |
| HBM 1/2（148 GB） | 2× | 94.80% | 273.3（过载） | 421 | 现实 hook | -0.33 | -5.9% | -20% | -15% | -0.33 | -5.9% | +72% | +67% | +83% | +75% | 否 |
| HBM 1/2（148 GB） | 2× | 94.80% | 273.3（过载） | 421 | 理想 hook | +0.78 | +14.2% | +32% | +30% | +0.78 | +14.2% | +94% | +89% | +59% | +75% | 是 · 保留 |
| HBM 1/4（74 GB） | 1× | 95.72% | 116.8 | 3.59 | 现实 hook | -0.17 | -3.8% | -134% | -123% | -0.17 | -3.8% | +65% | +68% | +191% | +69% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/4（74 GB） | 1× | 95.72% | 116.8 | 3.59 | 理想 hook | +0.37 | +8.1% | +57% | +54% | +0.37 | +8.1% | +69% | +71% | +16% | +69% | 是 · 保留 |
| HBM 1/4（74 GB） | 1.5× | 95.28% | 190.2 | 143 | 现实 hook | -0.43 | -8.5% | -48% | -38% | -0.43 | -8.5% | +95% | +91% | +130% | +98% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/4（74 GB） | 1.5× | 95.28% | 190.2 | 143 | 理想 hook | +0.65 | +13.1% | +52% | +47% | +0.65 | +13.1% | +99% | +99% | +53% | +98% | 是 · 保留 |
| HBM 1/4（74 GB） | 2× | 94.80% | 273.3（过载） | 431 | 现实 hook | -0.33 | -5.9% | -16% | -12% | -0.33 | -5.9% | +73% | +67% | +79% | +74% | 否 |
| HBM 1/4（74 GB） | 2× | 94.80% | 273.3（过载） | 431 | 理想 hook | +0.78 | +14.2% | +30% | +29% | +0.78 | +14.2% | +93% | +89% | +60% | +74% | 是 · 保留 |

#### Qwen coder

| 池 / HBM | 负载 | 共享池 命中率 | 共享池 NPU | 共享池 P95 (s) | hook | 保留：Δ命中 (pt) | 保留：NPU 省 | 保留：TTFT 均值 | 保留：P95 | +局部性：Δ命中 | +局部性：NPU 省 | +局部性：TTFT 均值 | +局部性：P95 | 局部性/路由增量 P95 | 对照：共享池 + TTFT 路由 P95 | 达标 / 来源 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 池 3.5 TB | 1× | 64.76% | 127.7 | 0.624 | 现实 hook | +0.29 | +0.6% | +1% | +0% | +0.10 | +0.2% | +2% | +1% | +1% | +1% | 否 |
| 池 3.5 TB | 1× | 64.76% | 127.7 | 0.624 | 理想 hook | +3.70 | +7.4% | +8% | +6% | +3.66 | +7.3% | +9% | +6% | +0% | +1% | 是 · 保留 |
| 池 3.5 TB | 1.5× | 62.76% | 199.3 | 78.7 | 现实 hook | +0.37 | +0.7% | -249% | -30% | -1.60 | -3.1% | +99% | +99% | +129% | +99% | 是 · 路由（共享池加同样路由也能拿到） |
| 池 3.5 TB | 1.5× | 62.76% | 199.3 | 78.7 | 理想 hook | +5.74 | +11.0% | -91% | +32% | +5.28 | +10.1% | +99% | +99% | +68% | +99% | 是 · 保留 |
| 池 3.5 TB | 2× | 60.99% | 274.2（过载） | 318 | 现实 hook | +0.45 | +0.8% | -50% | -20% | -2.01 | -3.7% | +38% | +50% | +69% | +50% | 否 |
| 池 3.5 TB | 2× | 60.99% | 274.2（过载） | 318 | 理想 hook | +7.37 | +13.7% | -23% | +4% | +6.37 | +11.8% | +81% | +85% | +81% | +50% | 是 · 保留 |
| 池 7 TB | 1× | 68.11% | 119.2 | 0.591 | 现实 hook | -0.03 | -0.1% | -0% | -0% | -0.04 | -0.1% | +1% | +0% | +0% | +0% | 否 |
| 池 7 TB | 1× | 68.11% | 119.2 | 0.591 | 理想 hook | +1.70 | +3.6% | +4% | +3% | +1.70 | +3.6% | +5% | +3% | +0% | +0% | 否 |
| 池 7 TB | 1.5× | 66.85% | 183.7 | 73.3 | 现实 hook | -0.09 | -0.2% | -4% | -4% | -0.17 | -0.4% | +100% | +99% | +103% | +99% | 是 · 路由（共享池加同样路由也能拿到） |
| 池 7 TB | 1.5× | 66.85% | 183.7 | 73.3 | 理想 hook | +2.83 | +5.9% | +35% | +36% | +2.83 | +5.9% | +100% | +99% | +63% | +99% | 是 · 保留 |
| 池 7 TB | 2× | 65.53% | 251.1（过载） | 344 | 现实 hook | -0.14 | -0.3% | -1% | -1% | -0.16 | -0.3% | +80% | +79% | +80% | +80% | 否 |
| 池 7 TB | 2× | 65.53% | 251.1（过载） | 344 | 理想 hook | +3.77 | +7.6% | +13% | +14% | +3.77 | +7.6% | +94% | +94% | +80% | +80% | 是 · 保留 |
| 标称：池 14 TB · HBM 296 GB | 1× | 70.46% | 113.2 | 0.565 | 现实 hook | -0.43 | -1.0% | -1% | -1% | -0.43 | -1.0% | -0% | -1% | +0% | +0% | 否 |
| 标称：池 14 TB · HBM 296 GB | 1× | 70.46% | 113.2 | 0.565 | 理想 hook | +0.34 | +0.8% | +1% | +1% | +0.34 | +0.8% | +2% | +1% | +0% | +0% | 否 |
| 标称：池 14 TB · HBM 296 GB | 1.5× | 69.84% | 172.3 | 50 | 现实 hook | -0.82 | -1.8% | -10% | -12% | -0.89 | -2.0% | +100% | +99% | +110% | +99% | 是 · 路由（共享池加同样路由也能拿到） |
| 标称：池 14 TB · HBM 296 GB | 1.5× | 69.84% | 172.3 | 50 | 理想 hook | +1.01 | +2.2% | +17% | +18% | +1.01 | +2.2% | +100% | +99% | +81% | +99% | 是 · 保留 |
| 标称：池 14 TB · HBM 296 GB | 2× | 69.14% | 232.8（过载） | 305 | 现实 hook | -0.51 | -1.1% | -1% | -2% | -0.52 | -1.1% | +91% | +91% | +92% | +93% | 否 |
| 标称：池 14 TB · HBM 296 GB | 2× | 69.14% | 232.8（过载） | 305 | 理想 hook | +1.63 | +3.6% | +6% | +6% | +1.63 | +3.6% | +99% | +99% | +93% | +93% | 否 |
| HBM 1/2（148 GB） | 1× | 70.46% | 113.2 | 0.565 | 现实 hook | -0.43 | -1.0% | -1% | -1% | -0.43 | -1.0% | -0% | -1% | +0% | +0% | 否 |
| HBM 1/2（148 GB） | 1× | 70.46% | 113.2 | 0.565 | 理想 hook | +0.34 | +0.8% | +1% | +1% | +0.34 | +0.8% | +1% | +1% | +0% | +0% | 否 |
| HBM 1/2（148 GB） | 1.5× | 69.84% | 172.3 | 55.5 | 现实 hook | -0.94 | -2.1% | -9% | -12% | -0.94 | -2.1% | +100% | +99% | +111% | +99% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/2（148 GB） | 1.5× | 69.84% | 172.3 | 55.5 | 理想 hook | +1.01 | +2.2% | +16% | +17% | +1.01 | +2.2% | +100% | +99% | +82% | +99% | 是 · 保留 |
| HBM 1/2（148 GB） | 2× | 69.14% | 232.8（过载） | 316 | 现实 hook | -0.52 | -1.1% | -2% | -2% | -0.52 | -1.1% | +91% | +91% | +93% | +93% | 否 |
| HBM 1/2（148 GB） | 2× | 69.14% | 232.8（过载） | 316 | 理想 hook | +1.63 | +3.6% | +6% | +6% | +1.63 | +3.6% | +99% | +99% | +93% | +93% | 否 |
| HBM 1/4（74 GB） | 1× | 70.46% | 113.2 | 0.564 | 现实 hook | -0.43 | -1.0% | -1% | -1% | -0.43 | -1.0% | -0% | -1% | +0% | +0% | 否 |
| HBM 1/4（74 GB） | 1× | 70.46% | 113.2 | 0.564 | 理想 hook | +0.34 | +0.8% | +1% | +1% | +0.34 | +0.8% | +1% | +1% | +0% | +0% | 否 |
| HBM 1/4（74 GB） | 1.5× | 69.84% | 172.3 | 64.8 | 现实 hook | -0.94 | -2.1% | -9% | -11% | -0.94 | -2.1% | +100% | +99% | +110% | +99% | 是 · 路由（共享池加同样路由也能拿到） |
| HBM 1/4（74 GB） | 1.5× | 69.84% | 172.3 | 64.8 | 理想 hook | +1.01 | +2.2% | +14% | +15% | +1.01 | +2.2% | +100% | +99% | +85% | +99% | 是 · 保留 |
| HBM 1/4（74 GB） | 2× | 69.14% | 232.8（过载） | 331 | 现实 hook | -0.52 | -1.1% | -2% | -2% | -0.52 | -1.1% | +92% | +91% | +93% | +93% | 否 |
| HBM 1/4（74 GB） | 2× | 69.14% | 232.8（过载） | 331 | 理想 hook | +1.63 | +3.6% | +5% | +6% | +1.63 | +3.6% | +99% | +99% | +93% | +93% | 否 |

![kvcm_gain_region](results/figures/locality/stress/kvcm_gain_region.png)
![stress_single_factor](results/figures/locality/stress/stress_single_factor.png)


### 压力敏感性【注入】（单因素 + 最坏组合）

【注入】全部压力点与网格都是人为设定；trace 数据集不改。切片 1/32、回放窗口 6 h（前 2 h 预热，主线为 10 h / 3 h），RoCE，链路 FCFS 排队模型。 压力点：跨机带宽 ×1/4、×1/10；每节点网卡背景流量均值 30/50/70%（各节点取 均值 × U(0.5, 1.5)，同时占出口与入口）；KV 传输字节 ×4、×8（HBM 与池按 token 容量不变，只放大传输，模拟 KV 大的模型）；最坏组合 = HBM 1/4 + KV ×8 + 跨机带宽 1/10 + 背景 70%。HBM 缩小见下一节增益网格。

“最忙出口负载”= 最忙节点（背景 + 池读需求）/ 链路容量；> 100% 表示链路饱和、排队无界增长。“KVCM + 局部性，TTFT 路由不计数据位置”是消融：放置与副本同 KVCM + 局部性，路由只看排队与命中。

#### Claude Code：TTFT P95（s）

| 压力点 | 扁平共享池（哈希条带、单副本） | + 写本机放置 | + 写本机 + 被动副本（Mooncake） | 哈希 + 热点复制两选一（TokenLake） | KVCM（现实 hook，哈希放置） | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | KVCM + 局部性，TTFT 路由不计数据位置（消融） |
|---|---:|---:|---:|---:|---:|---:|---:|
| 基线 | 1.41 | 1.38 | 1.64 | 1.41 | 1.54 | 1.15 | 1.16 |
| 跨机带宽 1/4 | 1.41 | 1.39 | 1.64 | 1.41 | 1.55 | 1.15 | 15.7 |
| 跨机带宽 1/10 | 1.43 | 1.41 | 1.66 | 1.43 | 1.57 | 1.15 | 508 |
| 背景流量 50% | 1.41 | 1.39 | 1.64 | 1.41 | 1.54 | 1.15 | 1.22 |
| 背景流量 70% | 1.43 | 1.41 | 1.67 | 1.43 | 1.57 | 1.15 | 322 |
| KV 传输 ×8 | 1.42 | 1.4 | 1.66 | 1.42 | 1.56 | 1.15 | 319 |
| 最坏组合 | 7.15e+04 | 6.91e+04 | 4.21e+04 | 1.44e+05 | 7.12e+04 | 1.56 | 2.35e+04 |

#### Claude Code：逐点明细

| 压力点 | 变体 | 命中率 | 读池请求占比 | 未掩盖读 均值 (ms) | 最忙出口负载 | TTFT 均值 (s) | TTFT P95 (s) | prefill NPU | 副本占池 | 热点复制 GB/s |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 基线 | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 3.41 | 1% | 0.404 | 1.41 | 116.8 | 0.0% | 0.00 |
| 基线 | + 写本机放置 | 95.72% | 3.3% | 1.1 | 1% | 0.4 | 1.38 | 116.8 | 0.0% | 0.00 |
| 基线 | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 1.01 | 1% | 0.451 | 1.64 | 123.6 | 24.9% | 0.00 |
| 基线 | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 3.41 | 1% | 0.404 | 1.41 | 116.8 | 0.0% | 0.00 |
| 基线 | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 4.91 | 1% | 0.439 | 1.54 | 121.3 | 0.0% | 0.00 |
| 基线 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 7.2% | 0.562 | 1% | 0.366 | 1.15 | 121.3 | 0.0% | 0.00 |
| 基线 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.54% | 81.0% | 12.5 | 24% | 0.377 | 1.16 | 121.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 4.82 | 4% | 0.406 | 1.41 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/4 | + 写本机放置 | 95.72% | 3.3% | 2.48 | 4% | 0.402 | 1.39 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/4 | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 2.13 | 4% | 0.454 | 1.64 | 123.6 | 24.9% | 0.00 |
| 跨机带宽 1/4 | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 4.82 | 4% | 0.406 | 1.41 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 6.22 | 4% | 0.441 | 1.55 | 121.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 5.7% | 0.837 | 2% | 0.367 | 1.15 | 121.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.42% | 81.2% | 230 | 91% | 4.6 | 15.7 | 124.6 | 8.0% | 0.00 |
| 跨机带宽 1/10 | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 8 | 11% | 0.412 | 1.43 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/10 | + 写本机放置 | 95.72% | 3.3% | 5.7 | 11% | 0.408 | 1.41 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/10 | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 4.62 | 9% | 0.46 | 1.66 | 123.6 | 24.9% | 0.00 |
| 跨机带宽 1/10 | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 8 | 11% | 0.412 | 1.43 | 116.8 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 9.18 | 10% | 0.448 | 1.57 | 121.3 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 4.5% | 0.863 | 2% | 0.368 | 1.15 | 121.3 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.04% | 81.0% | 998 | 208% | 281 | 508 | 134.1 | 26.1% | 0.00 |
| 背景流量 50% | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 3.99 | 70% | 0.405 | 1.41 | 116.8 | 0.0% | 0.00 |
| 背景流量 50% | + 写本机放置 | 95.72% | 3.3% | 1.74 | 70% | 0.401 | 1.39 | 116.8 | 0.0% | 0.00 |
| 背景流量 50% | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 1.54 | 70% | 0.453 | 1.64 | 123.6 | 24.9% | 0.00 |
| 背景流量 50% | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 3.99 | 70% | 0.405 | 1.41 | 116.8 | 0.0% | 0.00 |
| 背景流量 50% | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 5.45 | 70% | 0.44 | 1.54 | 121.3 | 0.0% | 0.00 |
| 背景流量 50% | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 6.3% | 0.74 | 69% | 0.366 | 1.15 | 121.3 | 0.0% | 0.00 |
| 背景流量 50% | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.52% | 81.1% | 71.9 | 93% | 0.443 | 1.22 | 122.0 | 1.6% | 0.00 |
| 背景流量 70% | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 7.68 | 96% | 0.411 | 1.43 | 116.8 | 0.0% | 0.00 |
| 背景流量 70% | + 写本机放置 | 95.72% | 3.3% | 6.13 | 96% | 0.408 | 1.41 | 116.8 | 0.0% | 0.00 |
| 背景流量 70% | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 4.83 | 96% | 0.462 | 1.67 | 123.6 | 24.9% | 0.00 |
| 背景流量 70% | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 7.68 | 96% | 0.411 | 1.43 | 116.8 | 0.0% | 0.00 |
| 背景流量 70% | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 8.87 | 96% | 0.448 | 1.57 | 121.3 | 0.0% | 0.00 |
| 背景流量 70% | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 5.5% | 0.873 | 95% | 0.367 | 1.15 | 121.3 | 0.0% | 0.00 |
| 背景流量 70% | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.12% | 80.7% | 726 | 107% | 187 | 322 | 132.2 | 23.7% | 0.00 |
| KV 传输 ×8 | 扁平共享池（哈希条带、单副本） | 95.72% | 3.3% | 6.87 | 9% | 0.41 | 1.42 | 116.8 | 0.0% | 0.00 |
| KV 传输 ×8 | + 写本机放置 | 95.72% | 3.3% | 4.71 | 9% | 0.406 | 1.4 | 116.8 | 0.0% | 0.00 |
| KV 传输 ×8 | + 写本机 + 被动副本（Mooncake） | 95.45% | 3.0% | 4.07 | 7% | 0.459 | 1.66 | 123.6 | 24.9% | 0.00 |
| KV 传输 ×8 | 哈希 + 热点复制两选一（TokenLake） | 95.72% | 3.3% | 6.87 | 9% | 0.41 | 1.42 | 116.8 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM（现实 hook，哈希放置） | 95.54% | 3.2% | 8.12 | 8% | 0.446 | 1.56 | 121.3 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 5.0% | 2.59 | 3% | 0.37 | 1.15 | 121.3 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 95.13% | 81.1% | 748 | 169% | 170 | 319 | 131.8 | 22.7% | 0.00 |
| 最坏组合 | 扁平共享池（哈希条带、单副本） | 95.72% | 28.3% | 1.01e+05 | 758% | 4.13e+04 | 7.15e+04 | 116.8 | 0.0% | 0.00 |
| 最坏组合 | + 写本机放置 | 95.72% | 28.3% | 9.8e+04 | 740% | 3.99e+04 | 6.91e+04 | 116.8 | 0.0% | 0.00 |
| 最坏组合 | + 写本机 + 被动副本（Mooncake） | 94.47% | 27.1% | 5.92e+04 | 525% | 2.43e+04 | 4.21e+04 | 148.5 | 59.4% | 0.00 |
| 最坏组合 | 哈希 + 热点复制两选一（TokenLake） | 94.32% | 27.0% | 2e+05 | 780% | 8.09e+04 | 1.44e+05 | 152.3 | 62.0% | 189.98 |
| 最坏组合 | KVCM（现实 hook，哈希放置） | 95.54% | 28.2% | 1.01e+05 | 754% | 4.12e+04 | 7.12e+04 | 121.3 | 0.0% | 0.00 |
| 最坏组合 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 95.54% | 27.9% | 37.4 | 95% | 0.477 | 1.56 | 121.3 | 0.0% | 0.00 |
| 最坏组合 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 94.82% | 83.2% | 3.15e+04 | 2826% | 1.39e+04 | 2.35e+04 | 139.7 | 32.6% | 0.00 |

#### Qwen coder：TTFT P95（s）

| 压力点 | 扁平共享池（哈希条带、单副本） | + 写本机放置 | + 写本机 + 被动副本（Mooncake） | 哈希 + 热点复制两选一（TokenLake） | KVCM（现实 hook，哈希放置） | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | KVCM + 局部性，TTFT 路由不计数据位置（消融） |
|---|---:|---:|---:|---:|---:|---:|---:|
| 基线 | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| 跨机带宽 1/4 | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| 跨机带宽 1/10 | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| 背景流量 30% | 0.565 | 0.565 | 0.568 | — | — | — | — |
| 背景流量 50% | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| 背景流量 70% | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| KV 传输 ×8 | 0.565 | 0.565 | 0.568 | 0.565 | 0.572 | 0.57 | 0.57 |
| 最坏组合 | 7.14e+03 | 6.62e+03 | 5.23e+03 | 1.97e+04 | 7.03e+03 | 0.57 | 2.31e+03 |

#### Qwen coder：逐点明细

| 压力点 | 变体 | 命中率 | 读池请求占比 | 未掩盖读 均值 (ms) | 最忙出口负载 | TTFT 均值 (s) | TTFT P95 (s) | prefill NPU | 副本占池 | 热点复制 GB/s |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 基线 | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.169 | 0% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 基线 | + 写本机放置 | 70.46% | 10.5% | 0.0554 | 0% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 基线 | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.0439 | 0% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 基线 | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.169 | 0% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 基线 | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.165 | 0% | 0.156 | 0.572 | 114.3 | 0.0% | 0.00 |
| 基线 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.6% | 0.0253 | 0% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 基线 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 0.285 | 2% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.294 | 1% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/4 | + 写本机放置 | 70.46% | 10.5% | 0.169 | 1% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/4 | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.144 | 1% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 跨机带宽 1/4 | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.294 | 1% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.281 | 1% | 0.157 | 0.572 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.6% | 0.0365 | 0% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/4 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 1.2 | 6% | 0.156 | 0.57 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/10 | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.554 | 2% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/10 | + 写本机放置 | 70.46% | 10.5% | 0.406 | 3% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/10 | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.35 | 2% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 跨机带宽 1/10 | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.554 | 2% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.521 | 2% | 0.157 | 0.572 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.6% | 0.0466 | 0% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 3.41 | 16% | 0.159 | 0.57 | 114.3 | 0.0% | 0.00 |
| 背景流量 30% | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.188 | 42% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 30% | + 写本机放置 | 70.46% | 10.5% | 0.0753 | 42% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 30% | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.0616 | 42% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 背景流量 50% | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.218 | 69% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 50% | + 写本机放置 | 70.46% | 10.5% | 0.111 | 69% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 50% | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.0934 | 69% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 背景流量 50% | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.218 | 69% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 50% | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.211 | 69% | 0.156 | 0.572 | 114.3 | 0.0% | 0.00 |
| 背景流量 50% | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.4% | 0.0287 | 69% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 背景流量 50% | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 0.709 | 71% | 0.156 | 0.57 | 114.3 | 0.0% | 0.00 |
| 背景流量 70% | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.449 | 95% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 70% | + 写本机放置 | 70.46% | 10.5% | 0.387 | 95% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 70% | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.339 | 95% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| 背景流量 70% | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.449 | 95% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| 背景流量 70% | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.426 | 95% | 0.157 | 0.572 | 114.3 | 0.0% | 0.00 |
| 背景流量 70% | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.5% | 0.0327 | 95% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| 背景流量 70% | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 3.68 | 96% | 0.159 | 0.57 | 114.3 | 0.0% | 0.00 |
| KV 传输 ×8 | 扁平共享池（哈希条带、单副本） | 70.46% | 10.5% | 0.467 | 2% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| KV 传输 ×8 | + 写本机放置 | 70.46% | 10.5% | 0.352 | 2% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| KV 传输 ×8 | + 写本机 + 被动副本（Mooncake） | 70.21% | 10.1% | 0.315 | 2% | 0.156 | 0.568 | 113.8 | 11.1% | 0.00 |
| KV 传输 ×8 | 哈希 + 热点复制两选一（TokenLake） | 70.46% | 10.5% | 0.467 | 2% | 0.155 | 0.565 | 113.2 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM（现实 hook，哈希放置） | 70.03% | 9.7% | 0.44 | 2% | 0.157 | 0.572 | 114.3 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 10.2% | 0.188 | 0% | 0.155 | 0.57 | 114.3 | 0.0% | 0.00 |
| KV 传输 ×8 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 70.03% | 53.4% | 2.65 | 12% | 0.158 | 0.57 | 114.3 | 0.0% | 0.00 |
| 最坏组合 | 扁平共享池（哈希条带、单副本） | 70.46% | 32.1% | 3.7e+03 | 158% | 4.77e+03 | 7.14e+03 | 113.2 | 0.0% | 0.00 |
| 最坏组合 | + 写本机放置 | 70.46% | 32.1% | 3.46e+03 | 156% | 4.45e+03 | 6.62e+03 | 113.2 | 0.0% | 0.00 |
| 最坏组合 | + 写本机 + 被动副本（Mooncake） | 69.61% | 30.8% | 2.74e+03 | 142% | 3.53e+03 | 5.23e+03 | 115.3 | 28.6% | 0.00 |
| 最坏组合 | 哈希 + 热点复制两选一（TokenLake） | 69.65% | 30.9% | 9.52e+03 | 158% | 1.37e+04 | 1.97e+04 | 115.3 | 27.9% | 20.32 |
| 最坏组合 | KVCM（现实 hook，哈希放置） | 70.03% | 31.4% | 3.63e+03 | 156% | 4.73e+03 | 7.03e+03 | 114.3 | 0.0% | 0.00 |
| 最坏组合 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 70.03% | 31.6% | 0.69 | 95% | 0.156 | 0.57 | 114.3 | 0.0% | 0.00 |
| 最坏组合 | KVCM + 局部性，TTFT 路由不计数据位置（消融） | 69.85% | 57.1% | 1.23e+03 | 250% | 1.59e+03 | 2.31e+03 | 114.7 | 4.9% | 0.00 |

#### 合成 Zipf 共享长文档负载在压力下（α = 0.6，最倾斜的一档）

| 压力点 | 变体 | 读池请求占比 | 未掩盖读 均值 (ms) | 最忙出口负载 | TTFT 均值 (s) | TTFT P95 (s) | 副本占池 | 热点复制 GB/s |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 跨机带宽 1/10 | 扁平共享池（哈希条带、单副本） | 16.7% | 13.7 | 38% | 0.137 | 0.222 | 0.0% | 0.00 |
| 跨机带宽 1/10 | 哈希 + 热点复制两选一（TokenLake） | 16.7% | 13.7 | 38% | 0.137 | 0.222 | 0.0% | 0.00 |
| 跨机带宽 1/10 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 11.8% | 0.228 | 0% | 0.123 | 0.125 | 0.0% | 0.00 |
| 跨机带宽 1/10 | + 写本机 + 被动副本（Mooncake） | 15.2% | 9.55 | 35% | 0.165 | 0.221 | 45.3% | 0.00 |
| 最坏组合 | 扁平共享池（哈希条带、单副本） | 77.8% | 7.29e+04 | 1498% | 1.32e+05 | 1.91e+05 | 0.0% | 0.00 |
| 最坏组合 | 哈希 + 热点复制两选一（TokenLake） | 70.8% | 2.27e+05 | 1433% | 4.11e+05 | 5.95e+05 | 65.0% | 500.11 |
| 最坏组合 | KVCM + 局部性（写本机 + 热页定向副本 + TTFT 路由） | 77.0% | 32.4 | 95% | 0.162 | 0.247 | 0.1% | 0.00 |
| 最坏组合 | + 写本机 + 被动副本（Mooncake） | 70.9% | 5.07e+04 | 1200% | 9.19e+04 | 1.33e+05 | 64.7% | 0.00 |



---

## 7. 增益四：热点 KV 弹性复制（共享 128K 长文档热点集中扫描）

目的：构造一个热点复制应当有收益的场景。少数节点很热，其他节点网卡有余量，同一份长文档被很多请求反复读。然后找复制从“净成本”转为“净收益”的拐点。合成负载，不改原有 trace；参数见 [§3](#3-全量参数与假设溯源表) 第 8 节，全量数据表见下文，图在 `results/figures/locality/hotspot/`。

```bash
cd kvcm/sim
LOC_H=10800,3600 PYTHONPATH=. python3 -m kvcm_sim.hotspot --jobs 4 --sets 2          # 主扫描：持有热文档节点数 1–14
LOC_H=10800,3600 PYTHONPATH=. python3 -m kvcm_sim.hotspot --jobs 4 --sets 0.5 --hot 1  # 对照：热集合 HBM 放得下
PYTHONPATH=. python3 -m kvcm_sim.locality_report
```

**设计**：
- 共享 128K token 长文档，热集合为集群 HBM 的 2×，热文档在 HBM 里互相挤出，约一半请求读池。
- 写本机放置下，热文档主副本只落在 n_hot 个节点。
- 到达率使全网池读需求约为全网出口容量的 20%。n_hot = 1、2、3 时热节点出口需求分别约为容量的 271%、136%、92%，其余节点有余量。
- 裁剪：回放窗口 3 h（前 1 h 预热）；热集合只扫 2× 一档主扫描，0.5× 只做 1 个热节点对照。

### 结论

**只有当数据被强制集中在少数节点、热节点出口需求接近或超过容量（本场景约 ≥ 90%）时，热点复制才是净收益。但扁平哈希池把热文档条带化到所有节点，热点从一开始就不存在，P95 始终 0.16 s；没有任何复制变体比它好 10% 以上。KVCM 热页定向副本只在“单节点持有全部热文档”这一档比“只路由”有收益，2 个及以上热节点时路由已经足够。**

1. **TokenLake 式热点复制对写本机**：热节点 1、2、3 个时，P95 分别从 559 s、135 s、12.5 s 降到 184 s、18.9 s、0.26 s（−67%、−86%、−98%），是净收益；4 个及以上时（热节点出口 ≤ 66%）变化 ≤ 3%，基本中性。代价集中在最热的一档：热节点 1 个时复制流量 19.4 GB/s，副本占池 37.5%，命中率 −1.1 pt，prefill NPU 从 68.5 升到 124；而且仍没有收敛（P95 184 s），因为复制流量从已经饱和的热节点出口出发。
2. **KVCM（热页定向副本 + TTFT 路由）对只路由**：热节点 1 个时，只路由把请求挤到唯一的热节点或排它的出口，P95 57 s；KVCM 在读者处留副本（读者刚拉到的字节就地留存，无额外复制流量），副本占池 22.6%，P95 0.174 s，命中率只降 0.03 pt。热节点 ≥ 2 个时，只路由已经是 0.15–0.16 s，KVCM 副本占池 ≤ 7%，不再有增益。
3. **被动副本（Mooncake 式）是净成本**：与集中度无关，副本占池约 48%，挤掉热文档，命中率 −5.3 pt，prefill NPU 从 68.5 升到约 333，P95 约 366 s。只有单热节点那一档它比写本机的 P95 低 34%，但两者都已失稳（367 s 对 559 s）。
4. **保留策略在这里不起作用**：只路由的两种（共享池 LRU 与 KVCM 保留）结果完全相同。
5. **对照：热集合 0.5× 集群 HBM（只做 1 个热节点）**：HBM 吸收了热文档，读池请求只占 7%（TTFT 路由下 0%），即使只有 1 个热节点，它的出口负载也只有 22%。所有变体的 P95 都是 0.134 s，复制没有用武之地，与之前的 Zipf 实验一致。所以热集合必须大到 HBM 放不下，才会出现上述拐点。
6. **拐点**：以热节点出口负载（需求/容量）为横轴，复制从中性转为净收益的位置在约 90%（3 个热节点）与 66%（4 个热节点）之间；单热节点（约 270%）时只有“读者就地留副本 + 位置感知路由”能收敛。

### 7.1 热点复制增益场景全量数据表与图表（由 `kvcm_sim.hotspot_report` 生成）

【注入】合成负载，不改原有 trace。每个会话从共享长文档集合里均匀选一篇（256 页 = 128K token，跨会话共享、不加盐），之后 1–4 轮问答。热集合取集群 HBM 的 0.5× 与 2×：2× 时热文档在 HBM 里互相挤出，读真正落到池上。写本机放置下，热文档主副本固定在 n_hot 个节点（等价于这几台节点上的加载器写入）；扁平哈希池按键条带化，不受影响。到达率在扁平池上标定（728599 会话/h 全规模），全网池读需求约为全网 RoCE 出口容量的 20%，所以 n_hot 小时热节点出口需求 > 容量，全网总需求 < 总容量。RoCE、链路 FCFS 排队、14 TB 池、切片 1/32、回放窗口 3 h（前 1 h 预热；截止时间裁剪）。

“净收益”判定：复制变体与同放置、同路由、不复制的对照比 TTFT P95（写本机 + 热点复制 / 被动副本 对 写本机；KVCM 热页定向副本 对 只路由（KVCM 保留））。


#### 热集合 0.5× 集群 HBM（154 篇文档 / 切片）

| 持有热文档节点数 | 变体 | 命中率 | prefill NPU | TTFT 均值 (s) | TTFT P95 (s) | 热节点出口负载 | 全网出口负载 | 读池请求占比 | 复制流量 GB/s | 副本占池 |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 扁平哈希池 | 99.16% | 68.5 | 0.135 | 0.134 | 2% | 2% | 7% | 0.0 | 0.0% |
| 1 | 写本机 | 99.16% | 68.5 | 0.136 | 0.134 | 22% | 2% | 7% | 0.0 | 0.0% |
| 1 | 写本机 + 被动副本（Mooncake） | 99.16% | 68.5 | 0.134 | 0.134 | 3% | 1% | 7% | 0.0 | 59.1% |
| 1 | 写本机 + 热点复制（TokenLake） | 99.16% | 68.5 | 0.136 | 0.134 | 21% | 2% | 7% | 0.0 | 0.5% |
| 1 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.134 | 0.134 | 0% | 0% | 0% | 0.0 | 0.0% |
| 1 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.134 | 0.134 | 0% | 0% | 0% | 0.0 | 0.0% |
| 1 | KVCM（热页定向副本 + TTFT 路由） | 99.16% | 68.5 | 0.134 | 0.134 | 0% | 0% | 0% | 0.0 | 0.0% |

复制相对不复制对照的 TTFT P95 变化（负 = 收益）：

| 持有热文档节点数 | 写本机 + 热点复制（TokenLake） 对 写本机 | 写本机 + 被动副本（Mooncake） 对 写本机 | KVCM（热页定向副本 + TTFT 路由） 对 只路由（KVCM 保留 + TTFT 路由，不复制） |
|---:|---:|---:|---:|
| 1 | +0% | +0% | +0% |

#### 热集合 2× 集群 HBM（618 篇文档 / 切片）

| 持有热文档节点数 | 变体 | 命中率 | prefill NPU | TTFT 均值 (s) | TTFT P95 (s) | 热节点出口负载 | 全网出口负载 | 读池请求占比 | 复制流量 GB/s | 副本占池 |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 1 | 写本机 | 99.16% | 68.5 | 386 | 559 | 271% | 20% | 49% | 0.0 | 0.0% |
| 1 | 写本机 + 被动副本（Mooncake） | 93.86% | 332.6 | 253 | 367 | 88% | 15% | 42% | 0.0 | 48.0% |
| 1 | 写本机 + 热点复制（TokenLake） | 98.04% | 124.4 | 133 | 184 | 97% | 24% | 48% | 19.4 | 37.5% |
| 1 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 43.3 | 57 | 114% | 8% | 45% | 0.0 | 0.0% |
| 1 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 43.3 | 57 | 114% | 8% | 45% | 0.0 | 0.0% |
| 1 | KVCM（热页定向副本 + TTFT 路由） | 99.13% | 70.0 | 0.145 | 0.174 | 67% | 5% | 46% | 0.0 | 22.6% |
| 2 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 2 | 写本机 | 99.16% | 68.5 | 99 | 135 | 136% | 20% | 49% | 0.0 | 0.0% |
| 2 | 写本机 + 被动副本（Mooncake） | 93.86% | 332.7 | 255 | 368 | 53% | 15% | 42% | 0.0 | 48.0% |
| 2 | 写本机 + 热点复制（TokenLake） | 98.85% | 83.7 | 14.4 | 18.9 | 64% | 22% | 49% | 10.7 | 33.0% |
| 2 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.14 | 0.157 | 34% | 5% | 46% | 0.0 | 0.0% |
| 2 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.14 | 0.157 | 34% | 5% | 46% | 0.0 | 0.0% |
| 2 | KVCM（热页定向副本 + TTFT 路由） | 99.15% | 68.7 | 0.14 | 0.155 | 30% | 4% | 46% | 0.0 | 7.1% |
| 3 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 3 | 写本机 | 99.16% | 68.5 | 5.66 | 12.5 | 92% | 20% | 49% | 0.0 | 0.0% |
| 3 | 写本机 + 被动副本（Mooncake） | 93.86% | 332.8 | 254 | 367 | 40% | 15% | 42% | 0.0 | 48.0% |
| 3 | 写本机 + 热点复制（TokenLake） | 99.16% | 68.5 | 0.158 | 0.259 | 87% | 20% | 49% | 0.6 | 6.6% |
| 3 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.139 | 0.151 | 15% | 3% | 47% | 0.0 | 0.0% |
| 3 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.139 | 0.151 | 15% | 3% | 47% | 0.0 | 0.0% |
| 3 | KVCM（热页定向副本 + TTFT 路由） | 99.16% | 68.5 | 0.139 | 0.151 | 14% | 3% | 47% | 0.0 | 0.1% |
| 4 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 4 | 写本机 | 99.16% | 68.5 | 0.147 | 0.193 | 69% | 20% | 49% | 0.0 | 0.0% |
| 4 | 写本机 + 被动副本（Mooncake） | 93.84% | 333.6 | 254 | 367 | 33% | 15% | 42% | 0.0 | 48.0% |
| 4 | 写本机 + 热点复制（TokenLake） | 99.16% | 68.5 | 0.146 | 0.187 | 66% | 20% | 49% | 0.3 | 2.8% |
| 4 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.139 | 0.151 | 7% | 2% | 48% | 0.0 | 0.0% |
| 4 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.139 | 0.151 | 7% | 2% | 48% | 0.0 | 0.0% |
| 4 | KVCM（热页定向副本 + TTFT 路由） | 99.16% | 68.5 | 0.139 | 0.151 | 7% | 2% | 48% | 0.0 | 0.0% |
| 7 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 7 | 写本机 | 99.16% | 68.5 | 0.143 | 0.17 | 41% | 20% | 49% | 0.0 | 0.0% |
| 7 | 写本机 + 被动副本（Mooncake） | 93.84% | 333.8 | 253 | 366 | 23% | 15% | 42% | 0.0 | 48.1% |
| 7 | 写本机 + 热点复制（TokenLake） | 99.16% | 68.5 | 0.143 | 0.169 | 40% | 20% | 49% | 0.2 | 2.1% |
| 7 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.138 | 0.148 | 2% | 1% | 49% | 0.0 | 0.0% |
| 7 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.138 | 0.148 | 2% | 1% | 49% | 0.0 | 0.0% |
| 7 | KVCM（热页定向副本 + TTFT 路由） | 99.16% | 68.5 | 0.138 | 0.148 | 2% | 1% | 49% | 0.0 | 0.0% |
| 14 | 扁平哈希池 | 99.16% | 68.5 | 0.141 | 0.163 | 20% | 20% | 49% | 0.0 | 0.0% |
| 14 | 写本机 | 99.16% | 68.5 | 0.142 | 0.167 | 21% | 20% | 49% | 0.0 | 0.0% |
| 14 | 写本机 + 被动副本（Mooncake） | 93.83% | 334.5 | 251 | 365 | 16% | 15% | 42% | 0.0 | 48.1% |
| 14 | 写本机 + 热点复制（TokenLake） | 99.16% | 68.5 | 0.142 | 0.166 | 21% | 20% | 49% | 0.2 | 2.7% |
| 14 | 只路由（共享池 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.137 | 0.144 | 0% | 0% | 49% | 0.0 | 0.0% |
| 14 | 只路由（KVCM 保留 + TTFT 路由，不复制） | 99.16% | 68.5 | 0.137 | 0.144 | 0% | 0% | 49% | 0.0 | 0.0% |
| 14 | KVCM（热页定向副本 + TTFT 路由） | 99.16% | 68.5 | 0.137 | 0.144 | 0% | 0% | 49% | 0.0 | 0.0% |

复制相对不复制对照的 TTFT P95 变化（负 = 收益）：

| 持有热文档节点数 | 写本机 + 热点复制（TokenLake） 对 写本机 | 写本机 + 被动副本（Mooncake） 对 写本机 | KVCM（热页定向副本 + TTFT 路由） 对 只路由（KVCM 保留 + TTFT 路由，不复制） |
|---:|---:|---:|---:|
| 1 | -67% | -34% | -100% |
| 2 | -86% | +172% | -1% |
| 3 | -98% | +2847% | -0% |
| 4 | -3% | +189616% | +0% |
| 7 | -0% | +214901% | +0% |
| 14 | -0% | +218859% | +0% |

![热点复制扫描](results/figures/locality/hotspot/hotspot_scan.png)



---

## 8. 附录：14 节点基线回放全量结果

模型：HBM 归推理引擎：每实例 296 GB 前缀缓存、纯 LRU，所有策略相同且不随 x 轴变化；KVCM 只管 DRAM 池（停顿期池保活 + 零引用优先）。x 轴与表中“池容量”只指 DRAM 池（标称 14 TB = 14 节点 × 1 TB）。

模型规格：DeepSeek-V4.1（即 V4.1-Flash）官方 config / 技术报告，全局 KV 按 BF16 存储 3,200 B/token（官方 FP4 口径为 890 B）；decode 写出的 KV 入缓存，主结果按“下一轮原样回传上一轮输出（含思维链）”计命中，末尾附“剥掉思维链”下界对照。

HBM 预算：vLLM `gpu_memory_utilization=0.85`，每 die 64 × 0.85 − 31.9 权重 − 4 激活 = 18.5 GB，每实例 296 GB（全集群 4.15 TB）；图中黄色带 = 收益工作区间（池 ≈ 1–2× 集群 HBM = 4.1–8.3 TB）。

### AgentX Claude Code (cc-traces-weka-062126-256k)

- 负载：全规模 10871 会话/h，383.1 req/s，理想命中 h* = 96.24%；仿真切片 1/32。

![mrc_cc256k.png](results/figures/mrc_cc256k.png)
![lost_cc256k.png](results/figures/lost_cc256k.png)
![ablation_cc256k.png](results/figures/ablation_cc256k.png)

#### 命中率–容量（MRC）数据

| 池容量 × 标称 | 池 TB | per-instance LRU | shared-pool LRU | KVCM（现实 hook） | KVCM（理想 hook） | 理想 h* |
|---:|---:|---:|---:|---:|---:|---:|
| 0.03125 | 0.44 | 91.28% | 91.34% | 91.33% | 91.32% | 96.24% |
| 0.0625 | 0.88 | 91.28% | 91.38% | 91.39% | 91.38% | 96.24% |
| 0.125 | 1.75 | 91.28% | 91.42% | 91.45% | 91.47% | 96.24% |
| 0.25 | 3.50 | 91.28% | 91.56% | 91.60% | 93.03% | 96.24% |
| 0.2961 | 4.15 | 91.28% | 92.15% | 92.09% | 93.54% | 96.24% |
| 0.5 | 7.00 | 94.36% | 94.62% | 94.46% | 95.38% | 96.24% |
| 0.5922 | 8.29 | 94.63% | 94.94% | 94.61% | 95.65% | 96.24% |
| 1 | 14.00 | 95.14% | 95.52% | 95.28% | 96.01% | 96.24% |
| 2 | 28.00 | 95.57% | 95.98% | 95.94% | 96.19% | 96.24% |

#### TTFT 与等效 NPU（DRAM 池 = 0.25 × 标称 = 3.50 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 91.28% | 91.28% | 0.68 | 0.15 | 2.67 | 2.67 | 259.8 | +0.0 | -7.9 |
| shared-pool LRU | 91.56% | 91.28% | 0.66 | 0.14 | 2.38 | 2.38 | 251.9 | +7.9 | +0.0 |
| KVCM（无 hook） | 91.56% | 91.28% | 0.66 | 0.14 | 2.38 | 2.38 | 251.9 | +7.9 | +0.0 |
| KVCM（现实 hook） | 91.60% | 91.28% | 0.66 | 0.14 | 2.31 | 2.31 | 250.9 | +8.9 | +0.9 |
| KVCM（理想 hook） | 93.03% | 91.28% | 0.55 | 0.14 | 1.64 | 1.64 | 210.4 | +49.4 | +41.5 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 0.25 × 标称）：

| 策略 \ 前一停顿 | first-turn（5% 请求） | <10s（82% 请求） | 10-60s（6% 请求） | 1-10min（5% 请求） | 10-60min（1% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 19.3% | 0.3% | 0.4% | 44.4% | 97.4% | 96.1% |
| shared-pool LRU | 19.0% | 0.1% | 0.2% | 42.7% | 97.3% | 96.1% |
| KVCM（现实 hook） | 19.0% | 0.1% | 0.2% | 42.3% | 96.2% | 96.1% |
| KVCM（理想 hook） | 19.0% | 0.1% | 0.2% | 23.1% | 90.0% | 96.1% |

#### TTFT 与等效 NPU（DRAM 池 = 1 × 标称 = 14.00 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.14% | 91.03% | 0.39 | 0.14 | 1.17 | 1.17 | 148.6 | +0.0 | -10.6 |
| shared-pool LRU | 95.52% | 91.28% | 0.36 | 0.14 | 1.10 | 1.10 | 137.9 | +10.6 | +0.0 |
| KVCM（无 hook） | 95.52% | 91.28% | 0.36 | 0.14 | 1.10 | 1.10 | 137.9 | +10.6 | +0.0 |
| KVCM（现实 hook） | 95.28% | 91.28% | 0.38 | 0.14 | 1.13 | 1.13 | 144.8 | +3.8 | -6.9 |
| KVCM（理想 hook） | 96.01% | 91.28% | 0.32 | 0.14 | 1.02 | 1.02 | 123.5 | +25.1 | +14.4 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 1 × 标称）：

| 策略 \ 前一停顿 | first-turn（5% 请求） | <10s（82% 请求） | 10-60s（6% 请求） | 1-10min（5% 请求） | 10-60min（1% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 8.8% | 0.4% | 0.3% | 0.3% | 35.4% | 94.6% |
| shared-pool LRU | 8.3% | 0.0% | 0.0% | 0.0% | 30.9% | 94.6% |
| KVCM（现实 hook） | 9.0% | 0.0% | 0.0% | 0.0% | 51.5% | 92.9% |
| KVCM（理想 hook） | 5.2% | 0.0% | 0.0% | 0.0% | 0.6% | 56.4% |

#### decode KV 命中口径对照：原样回传（主结果）vs 剥掉思维链（下界）

同一负载（到达率按原样回传口径校准）。剥掉思维链 = 下一轮输入不含上一轮 decode 写出的 token 序列，输出部分全部不命中。

DRAM 池 = 0.25 × 标称（3.50 TB）：

理想 h*：原样回传 96.24%，剥掉思维链 95.71%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 91.28% | 90.69% | 5.15% | 5.24% | 259.8 | 276.3 |
| shared-pool LRU | 91.56% | 90.94% | 4.87% | 4.98% | 251.9 | 269.3 |
| KVCM（现实 hook） | 91.60% | 90.99% | 4.82% | 4.94% | 250.9 | 268.2 |
| KVCM（理想 hook） | 93.03% | 92.46% | 3.34% | 3.39% | 210.4 | 226.1 |

DRAM 池 = 1 × 标称（14.00 TB）：

理想 h*：原样回传 96.24%，剥掉思维链 95.71%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.14% | 94.58% | 1.14% | 1.19% | 148.6 | 164.2 |
| shared-pool LRU | 95.52% | 94.99% | 0.75% | 0.75% | 137.9 | 152.6 |
| KVCM（现实 hook） | 95.28% | 94.75% | 1.00% | 1.00% | 144.8 | 159.4 |
| KVCM（理想 hook） | 96.01% | 95.48% | 0.24% | 0.24% | 123.5 | 138.2 |

#### HBM 预算敏感性：296 GB/实例（主结果）vs 360 GB/实例（激活不从 0.85 预算里扣）

DRAM 池 = 0.25 × 标称（3.50 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 91.28% | 93.03% | 91.28% | 93.03% | 259.8 | 209.2 |
| shared-pool LRU | 91.56% | 93.21% | 91.28% | 93.03% | 251.9 | 204.3 |
| KVCM（现实 hook） | 91.60% | 93.25% | 91.28% | 93.03% | 250.9 | 203.2 |
| KVCM（理想 hook） | 93.03% | 93.93% | 91.28% | 93.03% | 210.4 | 183.9 |

DRAM 池 = 1 × 标称（14.00 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.14% | 95.14% | 91.03% | 92.74% | 148.6 | 148.6 |
| shared-pool LRU | 95.52% | 95.52% | 91.28% | 93.03% | 137.9 | 137.9 |
| KVCM（现实 hook） | 95.28% | 95.28% | 91.28% | 93.03% | 144.8 | 144.8 |
| KVCM（理想 hook） | 96.01% | 96.01% | 91.28% | 93.03% | 123.5 | 123.5 |

### Codex × SWE-bench Pro (合成时间线)

- 负载：全规模 59259 会话/h，543.0 req/s，理想命中 h* = 96.54%；仿真切片 1/32。

![mrc_codex.png](results/figures/mrc_codex.png)
![lost_codex.png](results/figures/lost_codex.png)
![ablation_codex.png](results/figures/ablation_codex.png)

#### 命中率–容量（MRC）数据

| 池容量 × 标称 | 池 TB | per-instance LRU | shared-pool LRU | KVCM（现实 hook） | KVCM（理想 hook） | 理想 h* |
|---:|---:|---:|---:|---:|---:|---:|
| 0.03125 | 0.44 | 95.46% | 95.58% | 95.64% | 95.64% | 96.54% |
| 0.0625 | 0.88 | 95.46% | 95.78% | 95.86% | 95.84% | 96.54% |
| 0.125 | 1.75 | 95.46% | 96.26% | 96.25% | 96.21% | 96.54% |
| 0.25 | 3.50 | 95.46% | 96.49% | 96.49% | 96.54% | 96.54% |
| 0.2961 | 4.15 | 95.46% | 96.51% | 96.51% | 96.54% | 96.54% |
| 0.5 | 7.00 | 95.50% | 96.54% | 96.54% | 96.54% | 96.54% |
| 0.5922 | 8.29 | 95.48% | 96.54% | 96.54% | 96.54% | 96.54% |
| 1 | 14.00 | 95.48% | 96.54% | 96.54% | 96.54% | 96.54% |
| 2 | 28.00 | 95.48% | 96.54% | 96.54% | 96.54% | 96.54% |

#### TTFT 与等效 NPU（DRAM 池 = 0.25 × 标称 = 3.50 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.46% | 95.46% | 0.26 | 0.10 | 0.70 | 0.70 | 139.8 | +0.0 | -26.5 |
| shared-pool LRU | 96.49% | 95.46% | 0.21 | 0.10 | 0.68 | 0.68 | 113.2 | +26.5 | +0.0 |
| KVCM（无 hook） | 96.49% | 95.46% | 0.21 | 0.10 | 0.68 | 0.68 | 113.2 | +26.5 | +0.0 |
| KVCM（现实 hook） | 96.49% | 95.46% | 0.21 | 0.10 | 0.68 | 0.68 | 113.2 | +26.5 | -0.0 |
| KVCM（理想 hook） | 96.54% | 95.46% | 0.21 | 0.10 | 0.67 | 0.67 | 112.0 | +27.8 | +1.3 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 0.25 × 标称）：

| 策略 \ 前一停顿 | first-turn（3% 请求） | <10s（70% 请求） | 10-60s（26% 请求） | 1-10min（2% 请求） | 10-60min（0% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 0.0% | 1.1% | 1.1% | 4.9% | — | — |
| shared-pool LRU | 0.0% | 0.0% | 0.0% | 3.0% | — | — |
| KVCM（现实 hook） | 0.0% | 0.0% | 0.0% | 3.0% | — | — |
| KVCM（理想 hook） | 0.0% | 0.0% | 0.0% | 0.0% | — | — |

#### TTFT 与等效 NPU（DRAM 池 = 1 × 标称 = 14.00 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.48% | 95.41% | 0.26 | 0.10 | 0.70 | 0.70 | 139.0 | +0.0 | -27.0 |
| shared-pool LRU | 96.54% | 95.46% | 0.21 | 0.10 | 0.67 | 0.67 | 112.0 | +27.0 | +0.0 |
| KVCM（无 hook） | 96.54% | 95.46% | 0.21 | 0.10 | 0.67 | 0.67 | 112.0 | +27.0 | +0.0 |
| KVCM（现实 hook） | 96.54% | 95.46% | 0.21 | 0.10 | 0.67 | 0.67 | 112.0 | +27.0 | +0.0 |
| KVCM（理想 hook） | 96.54% | 95.46% | 0.21 | 0.10 | 0.67 | 0.67 | 112.0 | +27.0 | +0.0 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 1 × 标称）：

| 策略 \ 前一停顿 | first-turn（3% 请求） | <10s（70% 请求） | 10-60s（26% 请求） | 1-10min（2% 请求） | 10-60min（0% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 0.0% | 1.1% | 1.1% | 1.3% | — | — |
| shared-pool LRU | 0.0% | 0.0% | 0.0% | 0.0% | — | — |
| KVCM（现实 hook） | 0.0% | 0.0% | 0.0% | 0.0% | — | — |
| KVCM（理想 hook） | 0.0% | 0.0% | 0.0% | 0.0% | — | — |

#### decode KV 命中口径对照：原样回传（主结果）vs 剥掉思维链（下界）

同一负载（到达率按原样回传口径校准）。剥掉思维链 = 下一轮输入不含上一轮 decode 写出的 token 序列，输出部分全部不命中。

DRAM 池 = 0.25 × 标称（3.50 TB）：

理想 h*：原样回传 96.54%，剥掉思维链 95.92%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.46% | 94.78% | 1.12% | 1.18% | 139.8 | 156.6 |
| shared-pool LRU | 96.49% | 95.82% | 0.05% | 0.10% | 113.2 | 129.9 |
| KVCM（现实 hook） | 96.49% | 95.83% | 0.05% | 0.10% | 113.2 | 129.8 |
| KVCM（理想 hook） | 96.54% | 95.92% | 0.00% | 0.00% | 112.0 | 127.4 |

DRAM 池 = 1 × 标称（14.00 TB）：

理想 h*：原样回传 96.54%，剥掉思维链 95.92%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.48% | 94.86% | 1.09% | 1.10% | 139.0 | 154.5 |
| shared-pool LRU | 96.54% | 95.92% | 0.00% | 0.00% | 112.0 | 127.4 |
| KVCM（现实 hook） | 96.54% | 95.92% | 0.00% | 0.00% | 112.0 | 127.4 |
| KVCM（理想 hook） | 96.54% | 95.92% | 0.00% | 0.00% | 112.0 | 127.4 |

#### HBM 预算敏感性：296 GB/实例（主结果）vs 360 GB/实例（激活不从 0.85 预算里扣）

DRAM 池 = 0.25 × 标称（3.50 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.46% | 95.48% | 95.46% | 95.48% | 139.8 | 139.2 |
| shared-pool LRU | 96.49% | 96.52% | 95.46% | 95.48% | 113.2 | 112.5 |
| KVCM（现实 hook） | 96.49% | 96.52% | 95.46% | 95.48% | 113.2 | 112.5 |
| KVCM（理想 hook） | 96.54% | 96.54% | 95.46% | 95.48% | 112.0 | 112.0 |

DRAM 池 = 1 × 标称（14.00 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 95.48% | 95.48% | 95.41% | 95.46% | 139.0 | 139.0 |
| shared-pool LRU | 96.54% | 96.54% | 95.46% | 95.48% | 112.0 | 112.0 |
| KVCM（现实 hook） | 96.54% | 96.54% | 95.46% | 95.48% | 112.0 | 112.0 |
| KVCM（理想 hook） | 96.54% | 96.54% | 95.46% | 95.48% | 112.0 | 112.0 |

### Qwen-Bailian coder

- 负载：全规模 1626604 会话/h，735.7 req/s，理想命中 h* = 70.97%；仿真切片 1/32。

![mrc_qwen_coder.png](results/figures/mrc_qwen_coder.png)
![lost_qwen_coder.png](results/figures/lost_qwen_coder.png)
![ablation_qwen_coder.png](results/figures/ablation_qwen_coder.png)

#### 命中率–容量（MRC）数据

| 池容量 × 标称 | 池 TB | per-instance LRU | shared-pool LRU | KVCM（现实 hook） | KVCM（理想 hook） | 理想 h* |
|---:|---:|---:|---:|---:|---:|---:|
| 0.03125 | 0.44 | 64.71% | 64.71% | 64.73% | 64.71% | 70.97% |
| 0.0625 | 0.88 | 64.71% | 64.71% | 64.76% | 64.75% | 70.97% |
| 0.125 | 1.75 | 64.71% | 64.71% | 64.85% | 68.51% | 70.97% |
| 0.25 | 3.50 | 64.71% | 64.82% | 65.12% | 68.52% | 70.97% |
| 0.2961 | 4.15 | 64.71% | 65.11% | 65.41% | 68.56% | 70.97% |
| 0.5 | 7.00 | 68.19% | 68.18% | 68.14% | 69.87% | 70.97% |
| 0.5922 | 8.29 | 68.99% | 68.96% | 68.69% | 70.24% | 70.97% |
| 1 | 14.00 | 70.45% | 70.48% | 69.85% | 70.83% | 70.97% |
| 2 | 28.00 | 70.94% | 70.95% | 70.93% | 70.96% | 70.97% |

#### TTFT 与等效 NPU（DRAM 池 = 0.25 × 标称 = 3.50 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 64.71% | 64.71% | 0.17 | 0.09 | 0.62 | 0.62 | 127.7 | +0.0 | -0.3 |
| shared-pool LRU | 64.82% | 64.71% | 0.17 | 0.09 | 0.62 | 0.62 | 127.4 | +0.3 | +0.0 |
| KVCM（无 hook） | 64.82% | 64.71% | 0.17 | 0.09 | 0.62 | 0.62 | 127.4 | +0.3 | +0.0 |
| KVCM（现实 hook） | 65.12% | 64.71% | 0.17 | 0.08 | 0.62 | 0.62 | 126.6 | +1.0 | +0.8 |
| KVCM（理想 hook） | 68.52% | 64.71% | 0.16 | 0.08 | 0.59 | 0.59 | 118.0 | +9.7 | +9.4 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 0.25 × 标称）：

| 策略 \ 前一停顿 | first-turn（62% 请求） | <10s（6% 请求） | 10-60s（9% 请求） | 1-10min（17% 请求） | 10-60min（5% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 6.7% | 0.0% | 0.0% | 0.9% | 78.5% | 97.5% |
| shared-pool LRU | 6.6% | 0.0% | 0.0% | 0.4% | 78.5% | 97.5% |
| KVCM（现实 hook） | 6.0% | 0.0% | 0.0% | 0.6% | 76.1% | 97.2% |
| KVCM（理想 hook） | 6.6% | 0.0% | 0.0% | 0.1% | 0.2% | 0.0% |

#### TTFT 与等效 NPU（DRAM 池 = 1 × 标称 = 14.00 TB）

A3 TTFT = 2 × 950 拟合 TTFT（token 相关项按 V4.1 prefill 激活参数比 8/49 缩放）+ 未掩盖 KV 加载；NPU 数为全规模等效的 prefill 平均占用（D8a §8.2）。

| 策略 | 命中率 | 其中 HBM | TTFT 均值 (s) | P50 | P95 | P95（池走 ROCE） | prefill 占用 NPU | 相对 per-instance 省 | 相对 shared-pool 省 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 70.45% | 64.61% | 0.15 | 0.08 | 0.56 | 0.56 | 113.1 | +0.0 | -0.1 |
| shared-pool LRU | 70.48% | 64.71% | 0.15 | 0.08 | 0.56 | 0.56 | 113.0 | +0.1 | +0.0 |
| KVCM（无 hook） | 70.48% | 64.71% | 0.15 | 0.08 | 0.56 | 0.56 | 113.0 | +0.1 | +0.0 |
| KVCM（现实 hook） | 69.85% | 64.71% | 0.16 | 0.08 | 0.57 | 0.57 | 114.6 | -1.5 | -1.6 |
| KVCM（理想 hook） | 70.83% | 64.71% | 0.15 | 0.08 | 0.56 | 0.56 | 112.1 | +1.0 | +0.9 |

按前一停顿长度分组的复用损失（1 − h/h*，DRAM 池 = 1 × 标称）：

| 策略 \ 前一停顿 | first-turn（62% 请求） | <10s（6% 请求） | 10-60s（9% 请求） | 1-10min（17% 请求） | 10-60min（5% 请求） | >1h（0% 请求） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 0.4% | 0.0% | 0.0% | 0.0% | 3.7% | 94.7% |
| shared-pool LRU | 0.4% | 0.0% | 0.0% | 0.0% | 3.1% | 96.6% |
| KVCM（现实 hook） | 1.0% | 0.0% | 0.0% | 0.0% | 12.6% | 88.1% |
| KVCM（理想 hook） | 0.4% | 0.0% | 0.0% | 0.0% | 0.0% | 0.0% |

#### decode KV 命中口径对照：原样回传（主结果）vs 剥掉思维链（下界）

同一负载（到达率按原样回传口径校准）。剥掉思维链 = 下一轮输入不含上一轮 decode 写出的 token 序列，输出部分全部不命中。

DRAM 池 = 0.25 × 标称（3.50 TB）：

理想 h*：原样回传 70.97%，剥掉思维链 66.31%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 64.71% | 60.99% | 8.82% | 8.03% | 127.7 | 137.1 |
| shared-pool LRU | 64.82% | 61.06% | 8.66% | 7.92% | 127.4 | 136.9 |
| KVCM（现实 hook） | 65.12% | 61.37% | 8.24% | 7.46% | 126.6 | 136.1 |
| KVCM（理想 hook） | 68.52% | 63.97% | 3.45% | 3.54% | 118.0 | 129.5 |

DRAM 池 = 1 × 标称（14.00 TB）：

理想 h*：原样回传 70.97%，剥掉思维链 66.31%。

| 策略 | 命中率（原样回传） | 命中率（剥掉思维链） | lost reuse（原样） | lost reuse（剥掉） | prefill 占用 NPU（原样） | prefill 占用 NPU（剥掉） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 70.45% | 65.89% | 0.73% | 0.63% | 113.1 | 124.6 |
| shared-pool LRU | 70.48% | 65.92% | 0.69% | 0.60% | 113.0 | 124.5 |
| KVCM（现实 hook） | 69.85% | 65.42% | 1.57% | 1.35% | 114.6 | 125.8 |
| KVCM（理想 hook） | 70.83% | 66.18% | 0.20% | 0.20% | 112.1 | 123.9 |

#### HBM 预算敏感性：296 GB/实例（主结果）vs 360 GB/实例（激活不从 0.85 预算里扣）

DRAM 池 = 0.25 × 标称（3.50 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 64.71% | 66.20% | 64.71% | 66.20% | 127.7 | 123.9 |
| shared-pool LRU | 64.82% | 66.20% | 64.71% | 66.20% | 127.4 | 123.9 |
| KVCM（现实 hook） | 65.12% | 66.40% | 64.71% | 66.20% | 126.6 | 123.4 |
| KVCM（理想 hook） | 68.52% | 69.15% | 64.71% | 66.20% | 118.0 | 116.4 |

DRAM 池 = 1 × 标称（14.00 TB）：

| 策略 | 命中率（296 GB） | 命中率（360 GB） | 其中 HBM（296） | 其中 HBM（360） | prefill 占用 NPU（296） | prefill 占用 NPU（360） |
|---|---:|---:|---:|---:|---:|---:|
| per-instance LRU | 70.45% | 70.45% | 64.61% | 66.11% | 113.1 | 113.1 |
| shared-pool LRU | 70.48% | 70.48% | 64.71% | 66.20% | 113.0 | 113.0 |
| KVCM（现实 hook） | 69.85% | 69.86% | 64.71% | 66.20% | 114.6 | 114.6 |
| KVCM（理想 hook） | 70.83% | 70.83% | 64.71% | 66.20% | 112.1 | 112.1 |
