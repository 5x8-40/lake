# kvcm 代码架构（五层）

- 定位：kvcm 服务化（E10 重构 / E11 进程化 / E15 并行限速）的模块分层设计——E10 已完成（[PR #67](https://github.com/5x8-40/lake/pull/67)），本文是 E11 开工依据
- **版本基线**：mooncake **v0.3.13.post1**（master / client 同版本）；代码里的 `main` 能力名只是能力集名字，不代表版本基线
- 本文**不新增机制结论**——操作语义、完成信号、幂等性、能力事实全部引自 [D1-router-scheduling.md](D1-router-scheduling.md) / [D2-kv-operations.md](D2-kv-operations.md)；本文只把它们落成代码结构
- 语言：Python（继承现有 `demo/precopy/` 1577 行与 mooncake store_py 绑定、keys.py 与引擎算法一致）

## 分层总览

代码分五层，依赖方向只允许向下（L1 → L2 → L3 ← L4；L5 由 L4 持有）：

```text
L1 接口层     IntentReceiver / EventPublisher / InstanceWatcher        kvcm/api/
              进程对外通道；不含任何存储概念（IntentReceiver 已实现 gRPC。
              BlockStored 补发在 api/events.py 的 EventPublisher，由 daemon
              注入 TaskEngine。把地址交给索引与 InstanceWatcher 归 E13）
L2 编排层     TaskEngine（内置 FlowRegistry 分发）→ 各 Flow；Retain 未实现 kvcm/flows/
              只调 L3 接口；代码里不出现 seg / lease / client_id / PoolKey / rank
L3 原子操作层 KvOps：八操作 + 查询/跟踪 + 按前缀加锁（PrefixLockTable） kvcm/ops/
              抽象接口（语义规格 = D2 §1）+ capability 声明 + 前缀锁表
L4 适配层     MooncakeBackend = StoreClient（+ locate 注入）         kvcm/backends/mooncake/
              引擎侧子件   = KeyComputer + RankTopology                kvcm/engines/vllm/
L5 状态层     Ledger（sqlite，四类状态记录）                          kvcm/kvcm/ledger.py
```

核心思想：**原子操作屏蔽后端与引擎语义**——编排对任何存储后端、任何推理引擎成立；换后端换 StoreBackend，换引擎换引擎侧子件。

### 运行时数据流

谁把什么交给谁。实线是已接通的调用，虚线是设计要走、进程里还没接通的边（E13，以及把补发地址交给索引）。

```mermaid
flowchart TB
  Router["Router"]
  Ctrl["服务控制面 / K8s"]
  Index["索引, Router 侧"]
  Master["mooncake master<br/>RPC :50088<br/>HTTP :9003"]
  Vllm["vllm / vllm-ascend"]
  DB[("sqlite 文件")]

  subgraph proc["kvcm 进程"]
    Recv["IntentReceiver<br/>接收"]
    Watch["InstanceWatcher<br/>接收"]
    Pub["EventPublisher<br/>发送"]
    Eng["TaskEngine<br/>队列 · FlowRegistry · 闸挡 copy/move"]
    Cons["消费者协程 ×N"]
    Flow["L2 Flows<br/>Promote / Prefetch / Move<br/>Demote / Release / SessionEnd / Drain"]
    Ops["KvOps"]
    MB["MooncakeBackend"]
    KC["KeyComputer"]
    RT["RankTopology"]
    Seg["SegTopology"]
    SC["StoreClient"]
    Led["Ledger"]
  end

  Router -->|"已接通 gRPC<br/>SubmitIntent / GetTask<br/>Prefix + target"| Recv
  Recv -->|"已接通<br/>submit_intent 入队即返"| Eng
  Eng -->|"已接通<br/>出队"| Cons
  Cons -->|"已接通<br/>FlowRegistry 按 IntentKind 分发<br/>copy / move 过传输闸"| Flow
  Ctrl -.->|"待接通<br/>实例上下线事件<br/>实例标识 + TP 配置 + rank 与 seg 对应表"| Watch
  Watch -.->|"待接通<br/>实例拓扑注册<br/>locate 在生产环境的数据来源"| MB
  Flow -->|"已接通<br/>exists / promote / check_promote / copy / move…"| Ops
  Ops -->|"同一个对象<br/>调用进 MooncakeBackend"| MB
  MB -->|"已接通<br/>token_ids 算出 keys, 排出复制计划"| KC
  Vllm -->|"已接通 lazy import<br/>和引擎算得一致的 hash"| KC
  Seg -.->|"待接通<br/>seg 名单由调用方注入"| RT
  RT -.->|"待接通<br/>demo 环境: 按 rank 排好序的 seg 列表"| MB
  Seg -->|"已接通 HTTP<br/>GET /get_all_segments"| Master
  MB -->|"已接通<br/>控制面调用"| SC
  SC -->|"已接通 RPC<br/>batch_is_exist<br/>create_copy_task<br/>query_task<br/>batch_get_replica_desc"| Master
  MB -->|"已接通 HTTP<br/>GET /batch_query_keys 副本核验"| Master
  MB -->|"已接通写<br/>running 到 ready / failed / abandoned"| Led
  Led -->|"已接通读<br/>rebuild 取 running 行"| MB
  Led -->|"落盘"| DB
  Eng -->|"已接通<br/>闸外 READY 后补发一条 BlockStored<br/>失败只记日志"| Pub
  Pub -.->|"ZMQ 已发出<br/>索引订阅与 /register 归 E13<br/>本进程不调用"| Index
```

- `IntentReceiver`、`InstanceWatcher` 只接收，箭头从进程外进来。`EventPublisher` 只发送，箭头从进程里出去。三者互不调用
- **intent 的走法（E11）**：`SubmitIntent` 入队即返 `intent_id`。消费者 `exists` 后调用 `PromoteFlow.run(prefix, target=…)`：
  - 已在 target → `ready`（不过闸）
  - 仅盘 → L3 promote 等 memory（不过闸）
  - 需搬到 target → 注入的闸路径：闸外等段空间 → 前缀闸 → PrefetchFlow
  - copy 后 `check_promote(target)`；`QueryError` 当未就绪重试
  - 闸路径内 `AdmissionWait` 继续等，不记 FAILED；`IntentInputError` 记 FAILED
  - `ready` 后 `_on_ready`（保活 + `BlockStored`）
  - gRPC 协议本期未扩（只接通 `PREFETCH`，即前缀 × 目标实例）；其余 Flow（move / demote / release / session_end / drain）先由进程内 `TaskEngine.submit(IntentSpec)` 驱动，后续由两条路接入：
    - Router 下行：扩 gRPC 协议（归 E12 / D4）
    - 进程内控制面：`InstanceWatcher` 收到实例下线事件后触发 `DrainFlow`（归 E13），`ReleaseLoop` 按释放策略触发 `ReleaseFlow`
- Flow 调 `KvOps`（运行时即 `MooncakeBackend`）。copy / move 写 `Ledger`；`rebuild` 捞 running 行
- **实例拓扑的两条来路**：demo 环境没有注册通道，`RankTopology` 用探测法推断「哪个 rank 对应哪个 seg」（见 L4 节）；生产环境由实例启动时把自己的拓扑（TP 配置、rank 与 seg 对应表）经 `InstanceWatcher` 注册进来（D1 §3、E13）——两条来路汇成一个 `locate` 函数注入 backend
- `StoreClient` 走 master 的 RPC `:50088`。`SegTopology` 自己会打 HTTP `:9003` 的 `/get_all_segments`（查存储池当前挂了哪些 seg）。`RankTopology` 用这份名单做 demo 探测，这条探测装配还没接进进程。现在的进程入口是 `InstanceDirectory`：daemon 用 `--instance-segs` 做初始登记，locate 只返回该实例的段
- 虚线都是类已建、调用未接通：控制面到实例监听、`EventPublisher` 到索引。副本核验已经走 `GET /batch_query_keys`

### 模块依赖（参考）

三张图各回答一个问题：谁 import 谁、谁调谁、谁是构造参数。三张合起来说明一件事：**分层约束在代码里是成立的**——编排层（flows）只认识接口（ops），不知道存储后端是谁；引擎侧（engines）不认识存储后端；两边的组装只发生在一个地方：`MooncakeBackend` 的构造函数。

**谁 import 谁**（静态依赖）：

```mermaid
flowchart LR
  Api["api<br/>grpc_server/events/watcher"] --> Types
  Flow["flows/*<br/>（_task 共享任务轮询）"] --> Base["ops.base"]
  Flow --> Types["ops.types"]
  Base --> OCap["ops.capability"]
  Base --> Locks["ops.locks<br/>PrefixLockTable（按前缀加锁）"]
  Base --> Types
  Led["ledger"] --> Types
  BE["MooncakeBackend"] --> Base
  BE --> OCap
  BE --> Types
  BE --> Led
  BE --> SC["client<br/>StoreClient"]
  BE --> KC["engines.vllm.keys<br/>KeyComputer"]
  KC --> Types
  McCap["capability.py<br/>（mooncake 两版本能力表）"] --> OCap
  Seg["topology.py<br/>SegTopology"] --> Http["http_admin"]
```

- `engines.vllm.keys` 从 `kvcm.ops.types` 引 `IntentInputError`，不直接 import `ops.base`。`import kvcm.ops` 仍会经包的 `__init__` 加载 `ops.base`。`engines.vllm.topology`、`client`、`http_admin` 不 import 任何 kvcm 模块

**谁调谁**（运行时方法调用）：

```mermaid
flowchart LR
  Flow["L2 Flows"] -->|"exists / copy / move<br/>query_task / abandon / prefix_lock…"| Ops["KvOps<br/>（运行时是 MooncakeBackend）"]
  BE["MooncakeBackend"] -->|"keys_for_tokens<br/>build_plan"| KC["KeyComputer"]
  BE -->|"create_copy_task<br/>query_task / is_exist<br/>batch_get_replica_desc"| SC["StoreClient"]
  BE -->|"upsert 状态"| Led["Ledger"]
  BE -->|"locate(target)"| Loc["locate 函数<br/>（注入参数）"]
  SC --> M["mooncake master<br/>RPC :50088"]
  Seg["SegTopology"] -->|"HTTP /get_all_segments"| M
```

**谁是构造参数**（箭头 = 「作为参数传给」；创建对象时这些依赖从外部给进来，不是对象自己造的）：

```mermaid
flowchart LR
  Ops["KvOps 实现<br/>（实际给的是 MooncakeBackend）"] --> Flow["L2 Flows"]
  SC["StoreClient"] --> BE["MooncakeBackend"]
  KC["KeyComputer"] --> BE
  Loc["locate 函数"] --> BE
  Cap["capability 能力表"] --> BE
  Led["Ledger（可选）"] --> BE
  Adm["AdminClient 或 URL"] --> Seg["SegTopology"]
  TP["tp_size"] --> RT["RankTopology"]
```

- `MooncakeBackend` 自己不创建这些依赖——五个参数全从外部给（依赖注入）；换掉其中任何一个（比如换引擎的 KeyComputer），这个类的代码一行不动
- `locate` 是唯一没有对应 kvcm 模块的参数——它只是一个函数签名，生产环境由实例注册提供数据，demo 环境由 RankTopology 探测提供

## L1 接口层（进程对外通道）

| 模块 | 职责 | 出处 |
|------|------|------|
| IntentReceiver | 收 Router intent（E12）。协议：`SubmitIntent { prefix, target }`，入队即返；`GetTask` 查状态。intent ≠ command：TaskEngine → PromoteFlow 按池决定路径。不扩协议；move / pin / demote / remove 无 intent | D1 §4、`proto/kvcm_intent.proto` |
| EventPublisher | READY 后按目标实例补发一条 `BlockStored`（`kvcm/api/events.py` 的 `EventPublisher`，daemon 注入 `TaskEngine`）。每个实例一个 `--kv-event-endpoint`，第一次补发才绑定，进程退出才关；不调用 `/register`，把地址交给索引归 E13 | D1 §2 方案 a、E14 |
| InstanceWatcher | 实例上线/销毁接入 → 触发预热 / seg 副本处理；「端点→实例」「seg→实例」注册的权威来源（E13；先占位，事件源随 D4） | D1 §3、E13 |

- IntentReceiver / EventPublisher 两条通道与 D1 §4「两条单向通道」一致（intent 进来、事件发出去）；InstanceWatcher 是第三条接入（实例事件，归 D4/E13）

## L2 编排层（复合流程）

复合流程由原子操作编排而成（D2 §1「复合流程表」即规格），一个流程 = 一段只调 L3 的编排代码：

| 流程 | 编排 | 状态 |
|------|------|------|
| PrefetchFlow | exists → copy → query_task 到 READY。生产上由 PromoteFlow / TaskEngine 闸路径调用 | 已实现 |
| PromoteFlow | 不传 target：任意 memory + 反查持有方。传 target：已在 / 提回 / Prefetch copy，完成 = `check_promote(target)` → `ready`。可注入带闸 prefetch | 已实现 |
| MoveFlow | exists → move → query_task 到 READY（`source != target`）。生产上经 TaskEngine 闸路径与段容量准入调用 | 已实现 |
| DemoteFlow | 校验 → 停保活 → 等 lease TTL → `check_demote` 查盘确认 LOCAL_DISK；失败/取消按原时间戳恢复保活（无 READY） | 已实现 |
| ReleaseFlow | 三级释放：`SOFT` 停保活 / `DEMOTE` 转 `DemoteFlow` / `REMOVE` 停保活、`force=False` 等 TTL 后删 key（失败不恢复保活；无 READY） | 已实现 |
| SessionEndFlow | 批量前缀按策略走 `ReleaseFlow`（默认 `DEMOTE`，可选降级软释放；无 READY） | 已实现 |
| DrainFlow | 源实例前缀批量经 `MoveFlow`（默认）或 `PrefetchFlow`（`COPY`）迁往目标 + 可选宽限期；支持注入带闸回调（无 READY） | 已实现 |
| RetainFlow | retain（死前 move/copy 到还活着的段；DFS 另编，不走这个返回值） | 未实现（D2 §4） |

- **任务轮询复用**：`PrefetchFlow` 和 `MoveFlow` 共用 `kvcm/flows/_task.py`（提交、超时/取消排空、轮询、`abandon`）。
- **核验归属**：
  - copy / move：目标副本核验、`_watch`（撞车等副本）和 Ledger 终态迁移留在 L4 `query_task`，不挪到 L2——`plan`（key→seg 映射）归 L4 私有，挪出去会把 seg/key 漏进 L2，也会拆开 `rebuild()` 的恢复路径，且 `TaskStatus.READY` 本身就包含副本核验。
  - demote / remove：等 lease TTL 和查盘核验拆到 L2（`DemoteFlow` / `ReleaseFlow`），L3 补对应的单步方法，原 L3 `demote` / `remove` 保留。

- **失败处理**：生产路径走 `TaskEngine`，对外是 `PrefetchError`；`PrefetchFlow.run` 没有等待循环，直接调用会把 `AdmissionWait` 抛出去。exists 的 `QueryError` 不包装、可重试上抛。编程错误（KeyError、TypeError 这类代码 bug）不包装，直接向上抛。异常类型定义见 L3「失败语义」。各分支：

| 发生了什么 | 流程怎么处理 |
|-----------|-------------|
| exists 查询时 RPC 出错（QueryError） | 不包装，直接向上抛（可重试） |
| 前缀不在池（exists 返回 False） | 报错，不发起复制（复制了也没意义） |
| 复制提交中途出错（SubmitError） | 报错；已经落账的号由流程 `abandon`，账本是 abandoned；池里的传输不取消 |
| 查任务状态时 RPC 出错（QueryError） | 不报失败，等一会儿重查，直到超时 |
| 任务全部完成、但副本核验缺（VerifyError） | 报错，带缺哪些副本的明细 |
| 任务失败（FAILED） | 报错 |
| 超过时限没完成 | 先放弃跟踪（abandon，见 L3 节），再报错 |
| 目标段暂时放不下（AdmissionWait） | 闸路径（`_wait_then_run`）内再等，不记 FAILED；库直调 Prefetch 则上抛 |
| 段不存在（AdmissionStop） | TaskEngine 里包成 PrefetchError，这次预热停止 |

流程的步骤、数据流与失败分支：**[flows/prefetch.md](flows/prefetch.md)**（每流程一篇，新增流程同目录另立）。

## L3 原子操作层（核心抽象）

- 接口规格直接抄 D2 §1：八项操作的语义、完成信号、READY 有无、幂等性都已定型——本层把它们落成 Python 抽象基类
- 八项分三类（D2 §1）：**原子动作**（copy / move / keepalive / demote / promote / remove）、**元数据标记**（pin 的 soft；`pin(HARD)` 拒绝，hard 级 lease 保护走显式 `register_keepalive()` + `renew_once`，不改 hard pin 位）、**目的型**（retain——死前把副本放到还活着的 client 上，或写成 DFS，调用方看起来仍像一步）
- 完成信号：READY 的本义 =「可以把请求调度过来」（D2 §1）——copy / move / promote 有 READY（它们的完成都意味着「这个实例能接请求了」）；demote 降层后本就不能调度，没有 READY。retain 不产生「把请求调到源实例」的 READY。这个方法只表达 move/copy，返回任务号，再查副本确认已经在目标 client 上。空任务号不是完成信号，`query_task` 对它抛 `ValueError`。register_keepalive / unregister_keepalive / renew_once / pin / demote / remove 无 READY
- 幂等：同一个前缀对同一台实例，已经在复制就不重复发、已完成也不重复发（D1 §4）；后端侧重复调用也有幂等保护（D1 F11）

**接口形态（`kvcm/ops/`）**

- **接口只强制五个方法**：`capability / copy / query_task / abandon / exists` 为 abstractmethod；其余操作基类默认抛「适配器未接通」（UnsupportedCapabilityError）——第二后端接入时不必把全部操作先写成空实现；编排层判断可用性读 capability()，异常只是最后一道防线
- **任务凭据（TaskHandle）**：一次 `copy(前缀)` 在 mooncake 上是逐条 key 各发一个复制任务——一个前缀通常对应多条 key（块数 × rank 数），所以一次操作会产生多个任务。凭据里的 `task_ids` 装着这次操作的全部任务号，查询时一起查。任务号的类型对 L3 不透明（`tuple[object, ...]`）：mooncake 的任务号是两个整数组成的整数对，L3 原样保存、原样回传，不做字符串化（`str()` 化后真实绑定的 `query_task` 会报 TypeError）；要写进 Ledger 时由实现侧编码成 `"整数:整数"` 的字符串（`encode_task_id`/`decode_task_id`，重启可还原）
- **READY 规则**（本义 =「可以把请求调度过来」，D2 §1）：
  - copy / move：任务完成 + 目标侧副本核验通过（任务型，凭据里有任务号）
  - promote：L3 `promote(prefix)` 只打 N 次 `GetReplicaList`（默认 2）触发，不带 target、无 `TaskHandle`。READY = `PromoteResult.ready`。`check_promote(prefix, target=None)`：无 target 看任意 memory；有 target 看 `build_plan`；`QueryError` 当未就绪。`PromoteFlow` 传 target 时：已在 / 提回 / Prefetch copy，最后 `check_promote(target)`。TaskEngine：`exists` 一次后 `run_after_exists(target=)`；闸挡 copy 路径（目标已有副本时 copy 可为 no-op）。L3 提回不过闸。不做读删写。
  - **retain 返回 TaskHandle**——这个方法只表达 move/copy（D2 §4），返回这次搬运的任务号。DFS 不走这个返回值。空任务号抛 `ValueError`
  - 其余方法（register_keepalive / unregister_keepalive / renew_once / pin / demote / remove）无 READY
- **exists（查询，不是第九项管理操作）**：实现是 `batch_is_exist`，它有个副作用——被查到的 key 会被续租，所以预热前的存在性检查顺便就起了保活作用。两种结果必须分清：「不在池里」（key 确实没有 → 该预热）和「查询本身失败」（返回值不是 0/1/True/False，或列表长度和 key 数不一致 → 转成 QueryError 等一会儿重查）——把查询失败当成「不在池里」会误判成需要重新计算
- **abandon（放弃跟踪）**：kvcm 发起任务后要定期查它完成没有，这叫跟踪。abandon = 不再查了：删掉进程内的核验登记，Ledger 记为 abandoned，凭据从此失效（再查报 KeyError）。它**不是取消任务**——后端没有取消接口，传输可能照常完成。**abandon 之后不会自动删副本**：副本留在池里，按冷热策略自然降层、过期；要立刻删除得显式调 remove（操作已落地；ReleaseLoop 骨架仍不调用它，D1 §6）
- **拆给 L2 用的单步方法**（`demote` / `remove` 拆分后新增，供 `DemoteFlow` / `ReleaseFlow` 在 L2 自己管等待与重试）：
  - `validate_demote` / `check_demote`：降层前置检查、零副作用查盘
  - `remove_keys`：只做单次批量删 key，不等租约、不动保活
  - `lease_ttl_s` / `keepalive_registered_at` / `restore_keepalive`：读租约时长，以及查/按原时间恢复保活行
  - 原 L3 `demote` / `remove` 保留，旧调用方不受影响
- **按前缀加锁（`prefix_lock`，本次新增，实现在 `kvcm/ops/locks.py::PrefixLockTable`）**：
  - **解决什么问题**：同一条前缀上同时跑两个操作会打架——典型场景是 `demote` / `remove(force=False)` 停掉保活、干等租约到期落盘时，同前缀进来 `exists` / `renew_once` / 预热 / `promote` / `check_promote` / `pin(SOFT)`，读操作自动续租，把等待直接打穿
  - **怎么工作**：锁表按 `Prefix` 各配一把异步锁，同一条前缀同时只能有一个操作拿着锁执行、其余排队（不同前缀各自用各自的锁，互不耽误）；同一协程里嵌套调用（或它派生的子任务）可重入，不会自己锁死自己
  - **谁在用**：挂在 `KvOps` 基类，L2 各流程、L4 后端按前缀方法和 `KeepaliveLoop` 共用同一张锁表


### 失败语义

异常分三类（`kvcm/ops/base.py`）。生产路径走 `TaskEngine`，对外是 `PrefetchError`；`PrefetchFlow.run` 没有等待循环，直接调用会把 `AdmissionWait` 抛出去。exists 的 `QueryError` 不包装；`ValueError`（空任务号）是编程错误，直接传播：

| 异常 | 什么时候抛 | 调用方怎么办 |
|------|-----------|-------------|
| SubmitError | 提交任务的中途出错。已经落账的号由流程 `abandon`，账本是 abandoned；池里的传输不取消 | 视为失败；重试与否由编排层决定（重复提交有幂等保护，见下） |
| QueryError | 查任务状态、查副本时得不到可用结果（RPC / 短回 / `ok=false` 等） | 轮询阶段：等一会儿重查，不算失败；exists 阶段：不包装，直接上抛给调用方 |
| VerifyError | 已查清，成功条件不满足（终态，带明细）。copy/move：任务完成但目标缺内存副本；demote：每 key 的 `local_disk_replicas` 不够 | 视为失败 |
| ValueError | 任务号是空的。空任务号不是完成信号 | 编程错误，直接传播，不包装 |

**命名未决**：`VerifyError` 原偏 copy/move 核验；demote 无盘也用它。分类（`QueryError`=查不清 / `VerifyError`=查清不合格）保留；是否改名另定。

**重复提交不视为失败（等副本状态，代码里叫 `_watch`）**

- 场景：同一个预热请求发了两遍。第二遍的复制任务会全部失败——mooncake 发现同样的 key 已有任务在复制，报错 `OBJECT_HAS_REPLICATION_TASK`
- 处理：这种失败**不算失败**（语义出处 = D1 事实基线 F11：`OBJECT_HAS_REPLICATION_TASK` 按已在途处理，不当失败）。这些任务在 Ledger 里如实记 failed（它们确实没跑成），但流程不等它们——改为只定期检查副本到位没有：第一遍的任务正在搬同样的数据，搬完了，第二遍的目的就达到了
- 副本没到位时保持「进行中」，不报 VerifyError——这个状态下「缺副本」只意味着第一遍还没搬完
- 失败原因里混着撞车以外的原因（哪怕只有一条），整组按真失败处理

### 任务生命周期（以 copy 为例；等副本状态对外仍显示 `RUNNING`，不是 `TaskStatus` 的独立枚举值）

```mermaid
stateDiagram-v2
    state "进行中" as running
    state "等副本" as watch
    state "READY" as ready
    state "失败" as failed
    state "已放弃" as abandoned

    [*] --> running: copy 提交成功, Ledger 记 running
    [*] --> running: rebuild 恢复, 同组无失败行
    [*] --> watch: rebuild 恢复, 同组有失败行

    running --> running: 未终态或 QueryError, Ledger 不变
    running --> watch: 失败全是撞车, 撞车任务记 failed
    running --> ready: 全部成功且副本齐, Ledger 全组 ready
    running --> failed: 真失败或副本缺, Ledger 全组 failed
    running --> abandoned: 超时放弃, Ledger 全组 abandoned

    watch --> watch: 副本未到或核验 QueryError, Ledger 不变
    watch --> ready: 副本齐, 其余任务记 ready, 撞车任务保持 failed
    watch --> abandoned: 超时放弃, 撞车任务保持 failed, 其余 abandoned
```

- `进行中` 的四条出口就是 `query_task` 的四种结果：全是撞车进等副本；副本齐进 READY；真失败或核验缺进失败；编排层超时进已放弃
- 等副本状态不再查任务状态，只查副本；缺副本不报 VerifyError
- `rebuild` 的两个入口看同组任务里有没有失败行：没有则回「进行中」，有（撞车失败的行）则回「等副本」。整组都撞车失败的组没有 running 行，不会出现在这张图的入口


**capability 声明（显式，不藏在接口后面假装统一）**

- 版本基准：**目标基线 = mooncake main**——实现按 main 填充能力、按 main 语义实现；0.3.11 列仅为当前部署（demo 测试床 wheel）约束记录，部署升级后该列即废弃
- 初版清单（每项都能指回 D2 事实条目）。格内填写分两层：
  - **RPC**：master / C++ 客户端是否具备该能力（与 kvcm 语言无关）
    - 线协议 = ylt coro_rpc，序列化走 `rpc_types.h` 的 `YLT_REFL`（struct_pack 结构体反射。注意：这个宏 HA 快照落盘也在用，所以它不是「这是 RPC 协议」的专属证据；协议骨架在 `rpc_service.h`）
    - 没有独立的协议描述文件（无 `.proto` 类 IDL）：协议定义只在 C++ 结构体与编译产物里
    - 跨语言直连 = 自己实现一套协议客户端（编码规则、报文边界、函数 ID 都要从 C++ 源码反推），几千行且随版本漂移
    - 结论：kvcm 不看「RPC 有没有」，看下一条的「通道」
  - **通道**：kvcm（Python）当前实际可调 = store_py 绑定和 HTTP admin 两条路；**L2 按能力选路径看通道**
    - 绑定：`store_py.cpp` 的 pybind 绑定（v0.3.11 共 112 个 `.def` / @1fc27b6 共 120 个）；demo 部署的 `mooncake_transfer_engine_npu` wheel 是**官方 NPU 构建变体**（`scripts/build_wheel.sh` 改包名发布，同机制另有 `-efa` 变体），`create_copy_task` / `batch_get_replica_desc` 为 v0.3.11 原生绑定（`store_py.cpp:2682` / `:2660`），非 fork 私有
    - HTTP admin：两版本都有（端点见下「三条接入通道」节）
  - RPC ✓ 而通道 ✗ 时的处理顺序：
    1. **自封装 .so**：链 wheel 里的 `store.so`，不改 mooncake 源码。空写已经这样做：本地 `mooncake_pin_api.h` 声明类型，不读 wheel 里不存在的 C++ 头文件（见下）
    2. **替代实现**：原则 5
    3. **自研协议客户端**：最后手段
  - △ = 待 E6 核对

| 能力 | mooncake 0.3.11（历史部署） | mooncake 目标版本 v0.3.13.post1（当前基线；代码里沿用 main 名字） | 出处 |
|------|------------------------------|----------------------------|------|
| has_lease（读续租） | RPC ✓ 通道 ✓（`is_exist`） | RPC ✓ 通道 ✓ | D2 F9 |
| soft pin 事后加（空写） | RPC ✓ 通道 ✗（0.3.11/0.3.12） | RPC ✓ 通道 ✓（方案 1 + replica id 关闭地址复用误判；真机行为见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)。L2 未接） | D2 §2 |
| hard pin 事后改标记 | ✗（创建时固化，`pin(HARD)` 拒绝；要 lease 保护用显式 `register_keepalive()` + `renew_once`。lease 是 master 的 `default_kv_lease_ttl`，kvcm 不改） | ✗ | D2 §2 |
| can_copy_with_source（指定源复制） | ✗（move 才能指定源，且 `source` 必填） | ✗ | D2 F7 |
| has_offload / has_promotion（池通道降层/提回） | 降层通道 ✗（`/batch_query_keys` 无 disk 字段，主线 #2685 才加）。提回 ✓（`GetReplicaList`） | 降层 ✓：停保活 → 满 lease TTL → 确认 LOCAL_DISK。提回：L3 promote；PromoteFlow ±target；intent 经 TaskEngine，闸仅 copy | D2 §3 |
| has_per_key_demote（确定性立即降层） | ✗ | ✗ | D2 §3 缺口 |
| has_task_cancel（copy/move 任务取消） | ✗ | ✗ | D2 §1 审计 P9 |
| has_local_segment（kvcm 自己挂 DRAM 段） | RPC ✓ 通道 ✓（`setup(global_segment_size)` 启动时挂） | 同左 | D2 §4 |
| has_local_disk_mount（挂本机盘） | RPC ✓ 通道 ✓（`setup(enable_ssd_offload, ssd_offload_path)` 启动时挂，另有 `unmount_local_disk_segment`） | 同左 | D2 §4 |
| has_dfs_replica（共享 3FS 副本） | ✗ | RPC ✓ 通道 △（写入路径待 E6 核对） | D2 F13② |
| has_admin_query（零副作用核验） | ✗（HTTP 版有副作用：续租 + 计命中） | **HTTP ✓**。副本核验走 `GET /batch_query_keys`，用传输端点比段还在不在。提回打 `GetReplicaList`，完成看每 key 是否已有 memory | D2 F11b |
| has_tenant_quota（租户配额读） | ✗（channel NO；不是段剩余空间） | HTTP ✓（GET `/api/v1/tenant_quotas`）。租户配额记账，不能当段剩余空间用 | D2 F13 |

空写扩展的版本依赖不止 `SoftPinAction`：`UpsertEnd` 从 0.3.13 起改成 `ObjectMeta`，0.3.14-pre 起有 `has_read_lease` gate；完整版本表见 D2 §2「4. 版本依赖」。

- L2 按能力选路径（**看通道**）：D2 §3 的写穿/写回分支、§4 里仍登记的 DFS 前提，本质就是能力分支——本层把它落成显式声明。retained client 在这份主线上没有 RPC，通道关闭，L2 不选它
- 同一后端不同版本能力不同（0.3.11 vs main 已在表里）——capability 在适配器初始化时按版本填充，不写死在类上
- **声明，不探测**：`--capability` / 构造参数选哪张能力表，启动不探 master、不按版本号分叉。目标版本写在文档与部署约定里；flag 与真实 master 不一致时，运行到核验/操作才失败（daemon 对显式 `v0311` 会在进服务前拒启，因为那个 admin 查询有续租副作用）

**接口演进：KeySet（已定方向，待实施）**

- 问题：exists / copy / keepalive 等操作各自以 Prefix 为入参、各自算一遍 key。长序列下 key 计算不便宜（链式块 hash 逐块串行，块数 × rank 数 个 key 字符串），一次预热算两遍不合理
- 方案（已定，PR 合入后实施）：
  - L3 新增 `keys_of(prefix) -> KeySet`；`KeySet` = 不透明类型（内容 = 算好的 key 列表），与 TaskHandle 同一设计哲学——编排层持有、传递、不解释
  - 全部操作方法的入参从 `Prefix` 改为 `KeySet`：`exists(ks)` / `copy(ks, target)` / ……编排流程在开头算一次，之后全程复用
  - `Prefix` 保留在入口：intent 载荷、幂等键（前缀 × 实例）、Ledger 记 token_ids 的输入
  - 不选「keys 裸露进编排层」：PoolKey 出现在 L2 违反原则 1；不选「backend 内缓存」：引入缓存增长管理与淘汰语义
  - 影响面：KvOps 全部方法签名 + MooncakeBackend + PrefetchFlow + 测试；rebuild 内部重算路径不变（它本来就从 token_ids 现场算）
  - **同批实施（都动方法签名，一次改完）**：`wait_ready` 挪进 ops——「等到 READY」的轮询循环从 flow 挪进 ops（跨流程通用件：Drain/Retain 同样需要等；flow 只剩编排 exists → copy → wait_ready）
- **`PrefetchError` → `FlowError`（同批，但独立于 KeySet）**
  - 为什么改：这个名字把出口异常绑在预热上。Drain、Retain 接进来时，同一个「流程执行失败」的出口只能叫 PrefetchError，读代码的人会以为只有预热才会有。
  - 为什么和 KeySet 同一批：两者都要改 `KvOps` 的方法签名与全部调用点。分两次做，等于把同一批签名改动做两遍、测试改两遍。
  - 两者没有依赖关系：`FlowError` 只是重命名加放宽语义，可以先做；放在同一批是为了少改一遍，不是因为必须先有 `KeySet`。
  - 现状：仍是 `PrefetchError`（新增的 Move / Demote / Release / SessionEnd / Drain 各自有独立错误类），这批接口演进已登记在 [issue #85](https://github.com/5x8-40/lake/issues/85) K9，留到与 `KeySet` 同批改造。

## L4 适配层（两个正交维度）

适配分两个正交维度：**存储后端**与**推理引擎**——两者各自独立可换。`MooncakeBackend` 的字段是 `StoreClient` 和 `KeyComputer`（算 key、做 `build_plan`）。

先解释三个容易混淆的东西：

- **locate**：进程内一份目录，实例 → rank 有序段名单（`InstanceDirectory`）。intent 和 copy / move / remove 的入参没有 segment，操作内部自己 locate。没登记的实例报错，不退回别人的段。`--instance-segs` 只在进程拉起时做初始登记；启动时打 `GET /get_segments_detail`，要求每个配置值满足 `segment_name == te_endpoint == 配置`（否则 copy 认段名、核验认端点会对不上）。生产环境的上下线仍归 InstanceWatcher（本次不做）
- **SegTopology**：查 master 当前挂了哪些 seg（HTTP `/get_all_segments`）——存储池视角的 seg 全量名单。它不知道 seg 属于哪个实例、哪个 rank
- **RankTopology**：demo 环境推断「rank ↔ seg」对应关系的探测机制。做法：从启动脚本写的 pidfile 找到 worker 进程树 → 读每个进程监听的 TCP 端口（`ss` 或 `/proc`，带超时）→ 拿端口与 SegTopology 给的 seg 名单比对（端口匹配上的 seg 就是这个进程的）→ 从进程名 `VLLM::Worker_TP<N>` 读出 rank 号 → 得到每个 rank 对应哪个 seg。任何一步对不上都直接报错（拿错对应关系 = 把 KV 复制到错误的机器内存）。生产环境不需要它——实例启动时自己把拓扑注册上来

### StoreBackend（存储后端适配）

**MooncakeBackend**（首个实现，`backends/mooncake/backend.py`）：

| 子件 | 职责 | 包路径 |
|------|------|--------|
| StoreClient | store 绑定生命周期（lazy import；connect/close，setup 失败先 close）+ **双通道**：控制类走绑定（create_copy_task / create_move_task / batch_remove / query_task / is_exist / batch_get_replica_desc）。副本核验走 `admin_main` 的 `GET /batch_query_keys`。提回仍用绑定的 GetReplicaList 累计命中。软钉空写走 `_get_pyclient_capsule` 拿回已建 client，扩展调 `MasterClient::UpsertStart` / `UpsertEnd`。保留登记的符号这个 wheel 没导出 | `client.py` + `http_admin.py` + `admin_main.py` + `native/` |
| SegTopology | 查 master 的 seg 名单（见上）；seg、client_id、lease 语义归这里 | `topology.py` |
| capability 填充 | 按连接上的版本填充（**构造必填**——不许默认冒充 main；目标基线 = **mooncake main**，0.3.11 仅为当前部署约束记录） | `capability.py` |

- **组装形态**：`MooncakeBackend(client, key_computer, locate, capability, ledger=None, submit_concurrency=4, executor=None, rpc_timeout_s=30, admin=None, promote_hits=2, lease_ttl_s=10, list_instances=None)`。`locate`（实例 → rank 有序 seg 列表）以可调用注入；`list_instances` 供 `memory_instance` 反查。`admin` 是主线 `GET /batch_query_keys` 客户端，副本核验、降层查盘、软钉取尺寸都用它。提回不拿 offload 端点对 seg 名，仍打 `GetReplicaList`。当前 daemon 用 `InstanceDirectory`（`--instance-segs`）。`RankTopology` 仍是 demo 探测，不是现在的进程入口。生产环境的上下线仍是 L1 InstanceWatcher。backend 不关心来源，本类不 import `SegTopology` / `RankTopology` / `AdminClient`，这三件不是它的字段
- **copy 实现**（发起式）：前缀 → KeyComputer 算 key → locate 得 seg → `KeyComputer.build_plan` 做 rank 映射（异构 TP 反向展开）→ 逐 key 提交；`query_task` 聚合判定 READY。**rank 映射归引擎侧**——存储适配零 key 格式依赖（换引擎本类不动）
- **exists 与 copy 目前各自独立算 key**：两个操作在接口上相互独立，同一前缀在一次预热里算两遍。短序列时成本可忽略，但长序列下不是——链式块 hash 逐块串行（token 数 ÷ block_size 次，不能并行），外加 块数 × rank 数 个 key 字符串。不设缓存（长驻进程的缓存增长管理问题更大）；正解见下「接口演进：KeySet」
- **seg 概念与 lease/client_id 语义归本层**：全是 mooncake 特有——放通用层会把后端概念带进通用接口
- **一个后端实例 = 一种 (源 TP, 目标 TP, put_step) 组合**：KeyComputer 的「key 按多少 rank 展开」规则在构造期定死（`kvcm/engines/vllm/keys.py::KeyComputer` docstring 记了完整前提链），换组合必须新建实例——编排层持多组合时按组合各建一个，不复用。**daemon 也是一种**：`--tp-size` / `--peer-tp-size` / `--put-step` 进程级，只建一个 KeyComputer；要服务多种组合就起多个进程，或编排层自持多 backend（本进程不做）
- **第二后端候选已登记在案**：昇腾 MemCache（`3rdparty/memcache`；kv-prefetch.md 待定项「生产默认走 MemCache，还是留 Mooncake」）——L3 抽象现在建正是时候；但只建一层接口，第二后端真接入时再修接口，不为假想后端过度设计

#### 三条接入通道（mooncake）

1. **client RPC 面**（`:50088`，coro_rpc）
   - 控制类操作全在这面（`RegisterRpcService` 注册 66 个方法）
   - 调用前必须先注册 client（UUID + 心跳）：控制类 RPC 的语义挂在 client UUID 上——任务校验「谁 Start 谁 End」、副本绑 seg 所在 client 的 liveness、下线清理按 client 走
   - kvcm 的接入方式只有一种：把动态库加载进进程、在进程里创建 client——store_py.so 是官方封装好的，自封装 .so 是自己补的，两者是同一件事。**所以 kvcm 在 master 眼里必然是一个 client**，这与它是否持有存储无关
   - store_py 与自封装 .so 必须共用同一个 client 实例/UUID：各注册一个 = 两份身份两份心跳，D2 §2 的 client_id 问题也会变成两份
2. **HTTP admin 面**（`:9003`，HTTP+JSON，无需 client 身份）
   - 查询/观测端点：`/batch_query_keys` `/query_key` `/get_all_keys` `/get_all_segments` `/query_segment` `/health` `/metrics` 等（0.3.11 在 `rpc_service.cpp`，main 拆到 `master_admin_service.cpp`）
   - `ForAdmin` 系列（零副作用核验）只在这面：它们是 master 进程内方法，不注册到 client RPC 面——RPC 调不到，HTTP 是唯一通道
   - 查询类走这面的好处：不用注册 client，kvcm 进程死了也不在 master 留任何状态
   - 版本差异：0.3.11 的 `/batch_query_keys` 走普通 `BatchGetReplicaList`（有续租副作用）；main 走 `BatchGetReplicaListForAdmin`（零副作用）
   - **客户端分批**：长前缀按请求行约 8KB 切 `GET`（只计 `GET {path} HTTP/1.1`，不含 header）。这是保守上限，**未与 master 真实限制校准**；单 key 编码后超限仍单独发出。超长 key / 极密前缀若踩到上游硬限，整批可能失败——要改就按目标版本实测或改 POST，不在 core 里猜
3. **C 接口**（`mooncake-store/include/store_c.h`，ctypes 可直调）
   - 数据面操作：put / get / is_exist / remove / register_buffer
   - put 的 config 带完整 pin 支持（`with_hard_pin`、`soft_pin_action` ENABLE/DISABLE/PRESERVE、TTL）——但注释明确这只是发布时的行为，即「写新 key 时挂 pin」：写新 key 是引擎的活，kvcm 不写新 key；kvcm 要的 pin 全是**事后操作**（key 已在池里）
   - 事后加/解 pin 的通道 = 空写 upsert（D2 F3/F12）。C 接口只有 put，没有 upsert。copy/move 在官方绑定里，副本核验走 HTTP admin。空写用 kvcm 自己的 `_empty_pin.so`，不给 mooncake 打补丁

**自封装 .so**（已落地的缺口只有空写 upsert。保留身份不在这份主线里，不用这个 .so 去补）：

- 已落地的空写：有条件可用（v0.3.13.post1）。方案 1 + replica id（关闭地址复用误判）；真机见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md)。L2 未接。
- 单 client：扩展必须用 `setup` 已建的那一个（`_get_pyclient_capsule`），禁止扩展内再 `RealClient::create()`。
  - 类型只写到 `master_client_`；偏移已与完整类对过。含 `pyclient.h` / `get_real_client()` 是退路，当前不走。
  - client_id：方案一（空写写成 kvcm UUID）。借名做不到。
  - End 失败（已匹配）：不 Revoke，抛异常，可能留 PROCESSING。不匹配才 Revoke。崩溃恢复不做。
  - 保留身份先不动。
- 为什么空写不从 Python ctypes 直调：
  - ctypes 能调 C 函数，但造不了 C++ 对象
  - 方法参数和返回是 C++ 类型（`std::string` 的内存布局（短字符串内嵌）、`UUID` struct、`tl::expected` 返回值），在 Python 里按字节拼这些对象 = 手工复刻编译器的类型布局，且布局随 libstdc++ 版本变
  - 中间这一层 C++ 用本地 `mooncake_pin_api.h` 声明类型，链接 `store.so` 的导出符号。wheel 里没有 mooncake 头文件，链接不读那些头
  - 备选：`cppyy`（JIT 解析 C++ 头文件直接调类，免手写封装；对 mooncake 头文件的兼容性待验证）。当前空写不用它
- 两个断点（E6）：
  1. 符号可见性：0.3.13.post1 `store.so` 导出 `MasterClient::UpsertStart` / `UpsertEnd` / `UpsertRevoke`。空写扩展链接这三个符号。`get_real_client` 是内联成员，不在动态符号表，当前空写也不调用它。
  2. ABI 匹配：手写头 + 本机编 so；升 wheel 须重编（无运行时 ABI 闸）。gcc/libstdc++ 与 wheel 构建环境一致性靠同机编。含 `pyclient.h` 的退路才要求 pybind11 **2.13.6**（@1fc27b6 `extern/pybind11` = 58c382a）；当前空写不转换 `MooncakeStorePyWrapper`。详见 D2 §2 手写 ABI 镜像约束。
- E6 另核：`/query_key` 的续租副作用在核验场景能否接受。保留身份的符号不用再找：1fc27b6 没有 `AddReplicaForRetainedClient`，`kRetained` 是外部 buffer 引用计数。另：demo wheel 的 `create_copy_task` / `batch_get_replica_desc` 为 v0.3.11 原生绑定（`store_py.cpp:2682` / `:2660`），上游原生支持 NPU（v0.3.11 tag 已有 `ascend_transport` 目录）

### EngineAdapter（引擎适配）

**VLLMAdapter**（分组名：代码里是 `KeyComputer` 与 `RankTopology` 两个类，无同名类）：

| 子件 | 职责 | 包路径 |
|------|------|--------|
| KeyComputer | 前缀 → hash 链 → PoolKey。key 格式直接从 vllm-ascend 库导入（两个版本的导入路径都试），保证和引擎算得一致；容器外没有库时回退到内置的格式副本并警告可能和引擎不一致，容器内有测试逐字节比对，用来兜住这个风险。`build_plan`：每条 key 映射到目标 seg（源和目标 TP 不同时按倍数归并）。PYTHONHASHSEED 必须为 0 的检查 | `engines/vllm/keys.py` |
| RankTopology | rank 与 KV 切片的对应关系（TP/PP/DP 切分；异构时 `max(tp_size, peer_tp_size)` 等于引擎的 `max(本机 TP, 对端 TP)`，见下方异构前置）；rank 与 seg 对号（探测：pidfile/进程树/ss//proc，跨机时把脚本源码经 ssh 送到目标机执行，ss/ssh 带超时） | `engines/vllm/topology.py` |
| 事件格式 | 引擎 KV 事件：`EventPublisher` 用上游 `BlockStored` / `EventBatch` / `ZmqEventPublisher` 构造并发送。一条事件装连续满块链；`hash_token_block_chain` 的 hash 发出前过 `maybe_convert_block_hash`，默认发低 64 位整数，不发原字节，也不发十六进制字符串；`group_idx` 补发填 0，同时 `kv_cache_spec_kind="full_attention"`；这次只覆盖纯文本全注意力，滑动窗口和 Mamba 不用这个 kind；`medium` 为 `MEDIUM_CPU`（`"CPU"`） | `api/events.py` |
| engine config | block_size / num_kv_heads / head_size / 层数读取（KV 大小估算） | 待做 |

- **KeyComputer 归引擎侧，不归存储侧**——PoolKey 的权威定义在**引擎**（引擎写 KV 时用的就是这个 key；kvcm 不定自己的格式，只是按同样的规则把 key 再算出来）；mooncake 对 key 无格式要求（不透明字符串），后端不掺和 key 语义
- **引擎之间 key 计算不一样**：vLLM 是链式 block hash（`vllm/v1/core/kv_cache_utils.py::hash_block_tokens`，`prefix_caching_hash_algo` + `init_none_hash` 的初始种子参与计算、block_size、Mamba/MLA 模型类型均影响结果）；SGLang 是 `RadixKey` = token id 序列本身（`sglang/srt/mem_cache/radix_cache.py`）——连 key 形态都不同（hash 值 vs token 序列）。KeyComputer 放通用层或存储侧都是放错了层
- **引擎强关联物全归本层**：key 计算、rank 拓扑、事件 schema、engine config——换引擎（如 SGLangAdapter）时 StoreBackend 一行不动
- **异构 TP 的引擎前置**（源 TP 与目标 TP 不同时才有；同构不用）
  - 两端引擎的 `PEER_TP_SIZE` 都填 `max(本机 TP, 对端 TP)`，两方向用同一组值，不要按方向翻成「对端」。大 TP 端这个值等于自身，mismatch 关掉是对的。kvcm 的 `--tp-size` 填一侧 TP，`--peer-tp-size` 填另一侧 TP（`run_e2e.sh` 传 `--tp-size` 为目标、`--peer-tp-size` 为源）。`max` 两边必须相等。不要把 `--peer-tp-size` 填成引擎环境变量那个 max
  - 小 TP 当源时，引擎必须按这个口径写 key。`pool_worker.py` 的 `_start_kv_transfer_threads` 构造收发线程时要传入 `worker=self`，同步 load 也要走 `_load_kv_tp_mismatch`。漏了的话，put 仍用本地 rank 名和全本地 head 切片；大 TP 一侧按 eff-rank 找 key，有的撞名读到错字节，有的直接 miss。小 TP 当消费者时，坏在 get：按本地 head 尺寸去读 eff key。两种都会让 kvcm 的 `exists` 报 `prefix not fully in pool`
  - 上游修复是 [vllm-ascend #15835](https://github.com/vllm-project/vllm-ascend/pull/15835)（2026-09-09 合入 main，merge commit `9f8773ea`）。实验镜像 `quay.io/ascend/vllm-ascend:v0.26.0rc1` 不含这次提交。rc2 同样不含；补丁按 rc1 上下文写，rc2 上能否 apply 未实测
  - rc1 用 `kvcm/demo/patch_tp_mismatch_worker.patch`（#15835 的 rc1 backport）。引擎树已含 `9f8773ea` 则不打。kvcm 进程里做不到这件事：`KVPoolWorker` 在引擎进程内，不在 kvcm 里
  - 现象与用法细节在 [demo/README.md](../demo/README.md)「异构 TP」

## L5 状态层

**Ledger**（sqlite，`kvcm/ledger.py`）：状态记录四类，按可丢性分级——

| 表 | 可丢性 | 内容 |
|----|--------|------|
| tasks 任务状态机 | 可丢 | task_id / handle_id（同组任务分组键）/ op / prefix_key / target / status（running/ready/failed/abandoned，写入校验）/ model_id / token_ids / 时间戳；`gc_tasks` 清超龄终态 |
| keepalive 保活注册表 | 不可丢 | prefix_key / model_id / token_ids（还原 Prefix 必需，重启后续上保活） |
| replicas 副本台账 | 半可丢 | 表在，还没有写入方。key / instance / verified_at（可从 master 副本查询重建） |
| sessions 会话绑定 | 不可丢 | 表在，还没有写入方。session_id / prefix_key / instance / model_id / token_ids |

- **记账归实现侧（L4 持有，L2 不直接碰）**：copy / query_task / abandon 时由 MooncakeBackend 经 Ledger 迁移状态——记账需要任务号的持久化编码与状态迁移的时机，两样都只在实现侧手里；编排层记账两头都缺还会漏分支
- **批量写入单事务**（多任务同迁移不出现半新半旧）；只管新建库（kvcm 未部署，不做老库迁移，旧结构文件删除重建）
- **单线程约束**：sqlite 连接 check_same_thread——E11 线程模型已定（见「运行时结构」节）：sqlite 调用全部经 Ledger 专用单线程 executor，天然串行免锁
- 部署形态：kvcm 单实例跟随 master（D2 §1）；上 HA 时再换 Redis/etcd

**重启恢复（`MooncakeBackend.rebuild()`；状态记录规格 = D2 §1）**

key/seg 不落库。输入只有 `status='running'` 的行。输出是内存里的两张登记表（backend 对象里的两个字典）：

- `_plans`：每个任务凭据对应哪个前缀、哪台目标实例、复制计划（哪条 key 发到哪个 seg）——恢复后 `query_task` 靠它继续跟踪
- `_watch`：哪些凭据处于「等副本」状态（同组里有撞车失败的任务）——恢复后这些凭据只查副本、不再查任务

**恢复范围**：恢复 copy 与 move。L3 promote 无任务号（`PromoteFlow` 内的 copy 按 copy 恢复）。源段不落库，恢复只重算目标侧 plan。

```mermaid
flowchart TD
    In["list_running_tasks<br/>列: task_id, handle_id, op<br/>model_id, token_ids, target"]
    Group["按 handle_id 分组<br/>用 rows 的第一行代表整组"]
    Gate1{"handle_id 空<br/>或 op 不是 copy/move<br/>或 token_ids 空"}
    Skip1["跳过这组"]
    Calc["Prefix + locate + KeyComputer<br/>keys_for_tokens 然后 build_plan"]
    Gate2{"locate 抛错<br/>或 plan 为空"}
    Skip2["跳过这组<br/>避免空核验变成 READY"]
    Plans["_plans 写入四元组<br/>Prefix, target, plan, handle_id<br/>TaskHandle 只含 running 的 task_id"]
    Sib["list_tasks_by_handle<br/>读同组全部行"]
    Gate3{"同组有 status=failed"}
    ToWatch["_watch 写入这些 task_id<br/>Ledger 不改, 撞车行仍是 failed"]
    ToRun["不写 _watch<br/>当作普通 running"]

    In --> Group --> Gate1
    Gate1 -->|是| Skip1
    Gate1 -->|否| Calc --> Gate2
    Gate2 -->|是| Skip2
    Gate2 -->|否| Plans --> Sib --> Gate3
    Gate3 -->|有| ToWatch
    Gate3 -->|无| ToRun
```

- 全部任务都撞车的组没有 running 行，进不了 `In`，所以没有指向 `_plans` 的出口
- 重算用本实例的 `KeyComputer`，不按行上的 `model_id` 过滤。多模型共用一个 Ledger 时会算错别人的任务；多模型前要先加「model_id 不符则跳过」
- 恢复进 `_watch` 之后，缺副本保持 RUNNING，不走 `VerifyError`

## 运行时结构（E11）

进程内分三层：**事件循环管调度与等待，线程池执行阻塞调用，Ledger 记账**。

### 执行模型

单事件循环 + 全部任务协程化 + `ThreadPoolExecutor` 只执行同步阻塞调用。

- **KvOps 接口 async 化**：`async def exists / copy / query_task / abandon / ……`——等待的源头（轮询 `sleep`、RPC 阻塞）全在 ops 实现内部，只有这一层 async 才能让等待挂起；只在 flow 外层包 async，省不到这些等待
- **阻塞调用走 executor**：mooncake 同步 RPC、sqlite 读写等，经 `loop.run_in_executor` 交到自建池。mooncake 绑定等 RPC 时释放 GIL，executor 内多个 RPC 能真并行
- **线程池与任务数解耦**：executor 大小按 RPC 执行密度配（4~8），不随传输闸的名额数变。一个 copy 任务的生命周期以十秒计，其中 RPC 真正在执行的时间只占很小一部分，其余是 `await` 挂起——协程化后 100 个任务挂着也只占这几个线程
- **backend 共享态（`_plans`/`_watch`）无锁**：事件循环单线程，协程只在 `await` 点切换——字典操作不跨 `await` 就天然原子（纪律写进注释：禁止在 `_plans`/`_watch` 读写之间 `await`）
- **纪律（反例）**：协程里直接调同步阻塞函数 = 整个事件循环停摆（所有协程一起卡住）。阻塞调用用显式 `run_in_executor` 到自建池
- **RPC 卡死防护**：同步 RPC 在对端无响应时可能永不返回，线程被永久占死。协程侧用 `asyncio.wait_for` 给调用加超时：超时只**放弃等待**并抛 `QueryError`，不中断线程（Python 无法中断 C++ 调用），也不 `abandon`——由上层决定：`query_task` 的 `QueryError` 在 `PrefetchFlow` 里继续轮询到流程超时，`exists` 的直接记为这次 intent 失败。卡死的线程泄漏一个、由泄漏监控暴露。根治靠 RPC 自带超时参数（0.3.11 无，main 有 `MC_RPC_TIMEOUT_MS`，列入 E6）
- **async 化与 TaskEngine 同批做，不分两步**：签名 async + RPC 包 `run_in_executor` + `sleep` 换 `asyncio.sleep`、flow 轮询循环改 `await`——约一天工作量。不选「本期 flow 保持同步、并行提交留到以后」：并发提交（`asyncio.gather`）在同步代码里做不了，flow 到时**必须**改成异步——本期写的同步承接就是一份注定被拆掉重写的临时代码，flow 前后写两遍。既然改写躲不过，一次改完（并行提交已随本期落地，见「TaskEngine」节）

**厨房比方**：线程池 = 厨师（就几个，真正下锅的活只有他们炒）；协程 = 点菜单（来一张挂一张，挂一千张也不占厨师）；事件循环 = 前台（收单、叫号，绝不能自己进厨房）。两把闸：前缀闸 = 同时几桌在做（从下单占到上菜）；提交信号量 = 同时几口在点火（点着就让出）。**厨师数决定干活速度，单子数决定能接多少活、等待多便宜**——协程化不是让这批活更快，是让等待与排队免费。

**时序（一次预热，协程视角）**：

```mermaid
sequenceDiagram
    participant R as Router
    participant Recv as IntentReceiver
    participant Q as 队列 + 前缀闸<br/>终态才还
    participant W as 预热协程
    participant S as 提交信号量<br/>返回即还
    participant Ex as RPC 线程池
    participant M as mooncake master

    R->>Recv: SubmitIntent(prefix, target)
    Recv->>Q: 入队后立即返回 intent_id
    Note over W: 等队列、等前缀闸、等 sleep 时挂起，不占线程<br/>Router 拿到 intent_id 即返回，不等 READY
    W->>Q: get
    W->>Ex: exists（不过前缀闸）
    Ex->>M: batch_is_exist
    M-->>Ex: 在池
    Note over W: PromoteFlow(target=)<br/>已在 target → 直接 ready，跳过下面闸与 copy<br/>仅盘 → promote 等 memory（不过闸）再视需要 copy<br/>下面 loop 仅「需要 copy」时进入
    loop 闸外，直到计划第一条的目标段放得下或超时
        Note over W: 大小用 batch_get_replica_desc，一轮只取一次
        W->>M: GET /query_segment（只查计划第一条的目标段）
        alt 放不下，或管理端口暂时连不上
            Note over W: 睡 0.5 秒。不占前缀闸。大小不再重查
        else 段不存在，或预算到了还没有任务号
            Note over W: 停止这次预热，不记成复制失败
        end
    end
    W->>Q: acquire 前缀闸（不超过剩余预算）
    W->>M: 进闸后再查一次 /query_segment
    alt 仍然放不下
        W->>Q: release，回到闸外等
    else 复查通过
    rect rgb(232, 240, 254)
        Note over W,S: 每个 key 拿一次。同时在飞不超过 4。RPC 返回就 release。前缀闸在这整段都不还
        loop 逐 key
            W->>S: acquire
            W->>Ex: create_copy_task
            Ex->>M: RPC
            W->>S: release
        end
    end
    Note over W,Q: 本前缀的 key 已全部提交。前缀闸仍占着
    W->>W: 写 Ledger running
    loop 直到 READY、失败或超时
        W->>Ex: query_task
        Ex->>M: RPC
    end
    W->>W: 写 Ledger 终态
    W->>Q: release 前缀闸
    end
    W->>W: check_promote(target)；闸外注册保活，补发 BlockStored
```

- 线程只在 `Ex`（线程池）这一列出现：每个 RPC 执行的几毫秒
- 协程（W）挂起时不占线程
- `loop 逐 key` 是提交信号量的拿还，不是 key 必须串行；同时在飞 `create_copy_task` ≤ 4
- 等段剩余与过闸只发生在需要 copy 时。`check_segment_room` 默认通过；占段后端 override
- 图的提交/轮询是 copy 成功路径；失败/超时/取消同样归还前缀闸

**线程池大小**：

- **不用 `asyncio.to_thread` 的默认池**（`min(32, cpu+4)`，大小不可控）。阻塞调用是显式 `run_in_executor` 到自建池
- **RPC executor**：按 RPC 执行密度配（4~8），与传输闸的名额数**不绑定**——传输闸限「同时没做完的预热前缀数」（一个前缀的全部 key 都在 master 上，见下方 TaskEngine 节），线程只为 RPC 执行的那一瞬间服务
- **Ledger 专用单线程 executor**（`max_workers=1`）：sqlite 调用经 `run_in_executor` 到这个池——天然串行，不用加锁
- **线程卡死监控（未实现，登记 E6）**：线程池的线程数固定，恶化的是「可用线程」——线程卡在无响应的 RPC 里出不来，池的实际并发逐次递减，卡满即服务假死。要监控的是「某次 RPC 调用已经跑了多久还没返回」，而不是线程总数——需要按每次调用记下开始时间（当前没有这份数据）。
  - 当前用 `_rpc` 的 30 秒 `wait_for` 限制等待时间：协程侧最多等 30 秒就报错，**服务不会假死**（任务失败，但池继续接活）；慢性的线程占用仍在
  - 根治靠 mooncake 自带 RPC 超时（0.3.11 无；main 有 `MC_RPC_TIMEOUT_MS` / `MC_RPC_CONNECT_TIMEOUT_MS`）——升级并配置后这个问题自然消失，届时不需额外监控代码
- **取消落在并发提交上时，在飞的那批号会丢**（未修，登记）。具体是什么丢了、为什么，分三步说：
  1. `copy` 把 `plan` 里每个 `(key, seg)` 起一个子任务，每个子任务从**进程级**提交信号量拿到名额后调 `create_copy_task`，返回的号写进自己的槽 `slots[i]`。
  2. 父协程在 `await gather(*tasks)` 上等。此时被取消，`gather` 会把还没跑完的子任务**一起取消**——子任务正停在 `slots[i] = await self._rpc(...)` 这一行的 `await` 上，`CancelledError` 从那里抛出，赋值不会发生。注意：**被取消的是等待，不是那个 C++ 调用**——mooncake 侧的任务照旧建好、稍后会返回一个号，只是那个号没有任何变量接住，既不进 `slots`、不进 `_plans`、也不进 Ledger。
  3. 后果是**重启后没人跟踪这几个传输**：`rebuild()` 只扫 `status='running'` 的行（见 L5 节），没有行就没有跟踪，副本最后靠租约到期被池回收，而不是被确认 READY。
  - 规模：上限是**进程级**提交窗口，默认 `submit_concurrency=4` 个号——与有多少个 copy 同时在跑无关（信号量是所有 copy 共用的一把，见「TaskEngine」节的并发说明）。
  - 已经写进 `slots` 的照常落账（取消发生在它们之后）。另一种形状——某个 key 先失败、进到排空阶段再被取消——也照常落账：排空那步吞下取消、先记账再抛。
  - 「取消两次」（shield 记账期间又来一次取消）时记账会中断，那是极端场景，接受丢账——与上一条同源，都是「放弃等待不等于取消在跑的东西」。
  - 不修的理由：`_rpc` 是所有 RPC 的唯一入口，为一个调用点加回调或出参等于改整条通道。它与 `_rpc` 超时后线程继续跑是同一个形状——**放弃等待不等于取消线程**，Python 无法中断在跑的 C++ 调用。
  - 真要根治，方向是让 `_rpc` 支持「调用结束后把结果交给一个不依赖取消的回调」，届时所有调用点一起受益；这属于通道改造，不在当前实现范围。
- **同键双开靠 `setdefault` 装槽**：`submit_intent` 写入的唯一前置条件是槽为空——「先 `get` 再赋值」之间有空隙，两个 gRPC 线程同时提交同一键时，输家会覆盖赢家已入队的 PENDING，两个 `_admit` 各入队一次，同一前缀执行两遍。回归测试 `test_install_does_not_overwrite_queued_record` 把 `_records` 换成会停拍的字典来固定时序（`get` 在屏障放开后返回空槽；第二次 `__setitem__` 等 A 已 `queued` 再放行）；裸撞线程撞不出来，窗口只隔几条字节码
- **启动期 connect 借默认池的例外已消除**：RPC 池在 `connect` 之前创建，`connect` 用同一个池（借一个线程、用完即还，启动期无其他任务争用）

### TaskEngine

`asyncio.Queue` + `FlowRegistry` + 传输闸限并发 + 协程消费者，无优先级、不分轻重通道。

- **多 Flow 分发与终态**：
  - 分发：内置 `FlowRegistry`（`kvcm/task_engine.py` 新增，不是独立模块），按 `IntentKind` 映射到对应 Flow（`PREFETCH` / `PROMOTE` / `MOVE` / `DEMOTE` / `REMOVE` / `RELEASE` / `SESSION_END` / `DRAIN`），支持 `register_flow` 替换
  - 入口：
    - 进程内：`submit(IntentSpec)` / `run_spec(IntentSpec)`，供后续 `InstanceWatcher`（E13）、`ReleaseLoop` 及内部调用使用
    - gRPC：本期只接 `submit_intent(prefix, target)`（对应 `PREFETCH`），扩展协议归 E12 / D4
  - 终态：`IntentStatus` 区分两种完成态
    - `READY`：目标实例可以接请求（prefetch / move / 反查到持有方的 promote）
    - `DONE`：操作做完但没有可调度目标（demote / remove / release / session_end / drain / 反查不到持有方的 promote）；旧 gRPC `GetTask` 查到 `DONE` 暂按 `READY` 返回，proto 扩态归 E12
- **队列与拿取**：intent 进 `asyncio.Queue`；K 个协程循环 `get`（K 可以很大，协程便宜——在队列里等、在传输闸上等，都是协程挂起，不占线程）
- **传输闸 = `asyncio.Semaphore`（默认 4，参数化）**
  - 名额的边界：一个名额 = 一条已经放得下、还没到终态的传输前缀（copy 或 move）。
    - 注意分工：传输闸管的是「全进程最多同时传几条前缀」；「同一条前缀上的操作不能并行打架」归 `ops.prefix_lock`（见 L3 节）。
    - 进闸前先 `acquire`；进闸后复查段剩余，不够就 `release`、回闸外重等。
    - 复查通过，名额占到该前缀终态：提交流 + 轮询 + 副本核验。
    - keepalive 注册在 `release` 之后，不算在名额里。
  - 一个名额不等于一个复制任务：该前缀的**全部 key** 都会交给 master（32K token、tp=2 时约 512 个 key；4 个满额前缀约 4×512）。所以闸满时在传的不是 4 个任务。
  - 和 `submit_concurrency` 不重复，两把闸管的是不同的东西：
    - 前缀闸卡「已经决定提交、还没到终态的预热前缀」数，即 `max_concurrent`。
    - `submit_concurrency` 只包住 `create_copy_task` 这一次 RPC，返回即还，管建链速率。
    - 没有前缀闸时，排队前缀会以每次 4 个建链 RPC 的速度全部提交完：master 上叠着所有 plan，每个 handle 的 `query_task` 用 gather 并发查，整个 backend 共用一把、不超过 4（RPC 池只有 4~8 个线程）。
  - 不按 key 计，也不是带宽管控。带宽归 E15，网卡利用率限速仍不做。
- **闸外做两件事**（都在 `TaskEngine._wait_then_run`，闸是显式 `acquire` / `release`，没有 `async with`）
  - `exists` 探测：预热的前置检查，毫秒级 RPC，读即续租。
  - 等目标段放得下，下面单独列。
- **等段剩余查什么、怎么比**
  - 查哪一段：只查计划里的**第一条**（`build_plan` 的第一条就是 rank 0 的段，但代码认的是「计划第一条」，不写死 rank 0）。一次 `GET /query_segment`，0.3.11 在 `rpc_service.cpp`，主线在 `master_admin_service.cpp::HandleQuerySegment`。不用 `/get_segments_detail`。
  - 比什么：剩余 = 这一段的容量 − 已用。只加落在这一段上、且副本端点里还没有这一段的新字节；其它段的剩余和字节都不参与。
  - 新字节怎么加：先把**这一条前缀的全部 key** 加总，再和剩余比，不是每提交一个 key 比一次。所以同一批里前几个 key 还在传、后几个还没开始，都不会让这个总数变小。
    - 这里说的「这一批」= 本次准入的这条前缀展开出的全部 key，不是全池、也不是别的请求。
    - 反过来，别的请求的那一批不算在内：它自己加总、自己比。
  - 缺大小时：用本批已经读到的一个大小乘以缺的个数，日志标明是估算；一个大小都没有就停止，不填假数字。
  - 结论怎么用：这一段的新占用大于这份剩余，整批一个 key 都不发，闸外 0.5 秒后再查。每轮只重查这一次 `/query_segment`，不重查大小。
  - 放得下才去等前缀闸。等闸也吃同一段预算，到点还没提交就停。
  - 进闸后、`create_copy_task` 之前再查一次，不够就出闸继续等。
  - 预算：从开始等待算起。闸外这一次查询也吃剩余预算，到点就返回。
  - 停止条件：
    - 到点还没有任务号 → 停止这次预热，不记成复制失败。
    - 段不存在 → 立即停止。
    - 管理端口暂时连不上 → 等到超时。
- **这个判断盖不住什么**
  - 没查的段仍可能在 `CopyStart` 时 `NO_AVAILABLE_HANDLE`。只查一段是权衡的结果，不是保证每段都放得下。
  - 另一条前缀如果已经提交、但 master 还没在目标段划出缓冲区，`/query_segment` 的已用还没加上，这条剩余看不见它，两条都可能放行。彻底避开要在 master 上预留，或把复制串成一条，代价高。这一点接受：不加锁、不预留，判断只能少失败。
- **哪些操作过传输闸 / 不过闸**（这里说的闸指上面的传输闸 `max_concurrent`；另一把闸 `submit_concurrency` 只限单次建链 RPC 并发）
  - 过传输闸 + 段容量准入：copy（`PrefetchFlow` / `PromoteFlow` copy 路径）、move（`MoveFlow`）、以及 `DrainFlow` 内的子迁移（轮询期间占着名额，但不额外发建链）。
  - 不过传输闸：L3 promote、已在 target、demote / remove / release / session_end。
  - D2 §3 的另一条主动路径（读删写，数据经 kvcm）若启用，属 kvcm 发起的传输，要占闸。
- **重启恢复不占传输闸（已知窗口）**：`TaskEngine._track` 只轮询 `rebuild` 捞回的 handle，不 acquire 传输闸。轮询期间同样先拿 `ops.prefix_lock(prefix)`，避免恢复还在查副本时撞上同前缀的 `demote` / `remove`。重启后旧前缀全部仍在 master 上搬，新预热仍可占满名额。接受这个叠加——让恢复任务去等闸，轮询会被串行化。轮询前用 `target_of` 取出目标实例，READY 后与正常路径一样补发
- **READY 补发（E14，闸外）**：正常路径在前缀闸释放之后、intent READY 之前，`_on_ready` 先等保活落账（`register_await`），再按目标实例补一条 `BlockStored`。写入失败 / 没有端点 / 发送抛错只记日志，预热仍成功。发布器按实例懒绑定，只在 `TaskEngine.shutdown`（进程退出）时关，不跟实例下线
- **任务状态机**：队列位置 + Ledger `running` 迁移的组合，不另建状态存储
- **轻重任务统一协程**：保活、查询、promote 等轻任务也是协程，天然不占线程，且**不过传输闸**（见上）——不分优先级、不设单独通道；`session_end` 类可延迟任务排队无妨
- **并发提交（已落地）**：copy 的逐 key 提交用**进程级** `asyncio.Semaphore` 窗口（默认 4，`--copy-submit-concurrency`，所有 copy 共用一把），提交阶段从 N 倍往返时间缩到约（N ÷ 并发度）倍。窗口上限来自真机并发实验，见 [demo/EXPERIMENTS.md](../demo/EXPERIMENTS.md) #16/#17。**上限必须是进程级的**：传输闸允许 4 个前缀同时提交，若每个 copy 各持一把默认 4 的窗口，在飞建链就是 4×4。它只限建链 RPC 的在飞数，不替代前缀闸；网卡利用率限速归 E15。
- **排队超时**：intent 在队列等待的语义（等多久算放弃）随 E12 intent 字段一起定；执行超时沿用 flow 现有 `timeout_s`
- **失败态策略**（只留接口，随 E11 细化）：失败后的动作三种——① 重发；② 放弃这批任务，事后把留下的副本清掉（后端没有任务取消能力 P9——做不到中途取消，只能放弃跟踪、事后清副本）；③ 复制中途源实例下线时的处理（D5）。语义引 D2 §1 与 D5，不新造语义
- **编程错误停收**：连续 3 次，或最后一条消费者退出时，`_accepting=False` 拒新 intent。已经入队、还没被取走的，按 shutdown 同款收成 FAILED（`cancelled (shutdown, never started)`）。编程错误本身仍然向上抛，不吞掉

### KeepaliveLoop

- **为什么要保活**：mooncake 副本租约默认只有 5~10 秒（`types.h` `DEFAULT_DEFAULT_KV_LEASE_TTL`：0.3.11 = 5000ms，main = 10000ms）——预热完成后副本没人碰，5~10 秒内就可被驱逐；而真实流量晚于这个间隔到达是常态。保活 = 桥接「预热完成 → 首次流量」的空窗，**不是一直保**：窗口到即停租，之后副本冷热由池自己判断
- **占位策略 = 固定窗口**（READY 后续租一个可配置窗口，窗口到即停租注销）：会话期（依赖 E12 会话信号）与首次命中后停（依赖 E13/E14 命中信号）现在都没有信号，做不了；固定窗口什么都不依赖，且有明确终点（不会把副本变相钉死在热层）。窗口时长参数化，默认 10 分钟只是起步值（真机观察「预热完成到首次流量」的典型间隔后再调）
- **实现通道**：`KeepaliveLoop` 定期调 `renew_once` → `exists`（`batch_is_exist` / BatchExistKey，读即续租）。`MooncakeBackend.register_keepalive` / `unregister_keepalive` 只登记/注销同一张 Ledger 表，不改成 ProbeKey
- **形态**：协程定时器（事件循环内 `asyncio.sleep` 周期触发），不是独立线程
- **已知限制（量未测）**：默认约每 5s `sweep_once`，对表里每个前缀做一次全 key `batch_is_exist`。请求量与 sweep 延迟没有基线；保活前缀多或单前缀很长时，sweep 可能拖过周期。限流 / 分批 / 按前缀错峰要等真机量过再改，core 不先加策略
- **同前缀串行化**：
  - `sweep_once` 先拿 `ops.prefix_lock(rec.prefix)`，在锁里二次确认 `has_keepalive` 还在，才调 `renew_once`
  - 配合 L2 / L4 共用同一张前缀锁表（见 L3 节），避免 `demote` / `remove(force=False)` 停保活等租约到期时被续租打穿
  - 边界：只管本进程内的调用，外部引擎直接读写引起的续租拦不住

### ReleaseLoop / RetainLoop

只留类骨架——不调用已落地的 move / remove / demote。retain 在适配器上通道关闭，直接失败，不登记。职责：ReleaseLoop = 软释放 / demote / 主动 Remove 三级（D1 §6）；RetainLoop = retain 与计划下线编排（D2 §4）。

### 进程生命周期

- **启动**：`--admin` 必填，空则在进服务循环前返回 1。`--capability` 默认 `main`（核验走主线零副作用 `GET /batch_query_keys`）；显式 `v0311` 同样在进服务循环前返回 1，那个端点有续租副作用，能力集对不上（能力表是声明，见上「capability 声明」）。`--instance-segs` 启动核对 `segment_name == te_endpoint`。然后 `rebuild()` 接通——重启后恢复 running 任务的跟踪（见 L5 节）
- **优雅退出**（SIGTERM/SIGINT）五步：
  1. **停收 intent**——gRPC 入口关闭（`IntentGrpcServer.stop()`），`TaskEngine._accepting` 置假，`SubmitIntent` 返回 UNAVAILABLE
  2. **取消在途协程**（`task.cancel()`）——协程在 `await` 点收到 `CancelledError`；flow 捕获后做 abandon 处理（Ledger 记 abandoned；后端无任务取消能力 P9，传输不取消，副本清理归 remove）
  3. **等在途协程全部退出**——有界等待 5 秒（RPC 毫秒级 + abandon 记账毫秒级，余量充足）；**等满还有协程未退则不再等**，直接走后续步骤。未退的协程**不是**「随进程消失」：`run_in_executor` 的取消立刻生效（返回 `asyncio.Future`，不等线程函数结束），真正堵住它的是第 5 步那次同步 `Event.wait`——事件循环线程被它占住，被取消的协程在这段时间里一个都跑不了
  4. **KeepaliveLoop 停止**
  5. **等 RPC 线程结束，再 `StoreClient.close()`**——顺序不能反：`run_in_executor` 取消不等线程函数结束，先关 client 会与在途 RPC 并发（demo 实测的退出期崩溃正是这个形状）。等待有界（`shutdown_timeout_s`，默认 5 秒）。

     超时（RPC 卡住）时的处理：**立即 `os._exit(1)`，不走任何清理**。

     - 不能「跳过 close 然后正常返回」：`client` 是局部变量，函数返回会丢掉 Python 包装的最后一份引用，`~RealClient` 立刻调 `tearDownAll_internal()`——此时 RPC 线程还在绑定里，就是 demo 实测过的 teardown 竞态（abort RC=134 或挂住）
     - 这个析构发生在解释器收尾之前，也**不经过** mooncake 的 `std::atexit`，所以「反正要走 atexit」的假设是错的
     - 也不能主动 `client.close()`：那等于在在途 RPC 上 teardown
     - `os._exit` 跳过 GC / `__del__` / atexit，进程立即消失

     **为什么不在这里调 `close()`**：「退出前必须 close」这条经验针对的是「能正常收尾」的场合——不 close 会让清理推迟到退出期的 GC/atexit，而那条路径会与还在跑的传输线程冲突（demo 实测：abort RC=134 或挂住）。也就是说 close 的价值是**避开 atexit**，不是「不 close 会漏资源」。RPC 还停在绑定里时这个前提不成立：主动 close 和交给 GC 都是在在途调用上做 teardown，同一种崩溃。只有 `os._exit` 什么都不跑，不会崩。

     代价（都可接受）：kvcm 是主侧身份（`global_segment_size=0`，不挂 seg、不持存储），名下没有副本会因它消失而丢，master 靠 client TTL 回收；已提交的 ledger 行还在，正在写的那条丢掉，重启后 `rebuild` 从 `status='running'` 重建跟踪。
- 协程取消只在 `await` 点生效——不会在 RPC 执行中途切走，是干净的中断点。重启恢复只认 `status='running'` 的记录（SIGKILL 强杀场景：rebuild 当「还在跑」恢复跟踪）；abandoned 是终态，不恢复——abandon 的本意就是放弃跟踪

## 设计原则

1. **原子操作屏蔽后端与引擎语义**：L2 不出现 seg / lease / client_id / PoolKey / rank——这些词只允许出现在 L4
2. **能力显式，不假装统一**：后端差异走 capability 声明，L2 按能力分支；不在接口里塞进只有 mooncake 有的概念
3. **只建一层抽象**：L3 接口服务当前唯一后端（mooncake），第二后端（MemCache）接入时再修——不预判假想需求
4. **语义规格以 D1/D2 为准**：本文任何接口定义与 D1/D2 冲突时，改本文
5. **多实现方式：先实现一种，其余登记**：一个操作有多种实现方式时（D2 已有实例：retain = 搬到活 seg / kvcm 自己挂段挂盘 / DFS 副本，§4；降层写穿 vs 写回分支，§3；copy 无指定源能力时以 move 替代，F7），**优先实现一种**，其余作为已知替代方式登记在 API 文档（能力前提、语义差异、补齐条件），后续按 capability 逐个补——不同时实现多个

## 与 E10 / E11 / E15 的对位

- **E10（重构）✅ 已完成**（[PR #67](https://github.com/5x8-40/lake/pull/67)）：L3 抽象 + capability；demo 1577 行重组为 MooncakeBackend + 引擎侧子件 + Ledger；PrefetchFlow + L1 空骨架。测试 `kvcm/tests/`（pytest 全绿，1 例 skip（容器内上游漂移哨兵））；CI 路径隔离（`kvcm/kvcm/` 与 `kvcm/tests/` 改动跑 kvcm 单测，`kvcm/demo/` 改动跑 demo 冒烟，文档与 build.yml 自身不触发语言 job）
- **E11（进程化）🔁 实施中**（[PR #70](https://github.com/5x8-40/lake/pull/70)）：设计 = 本文「运行时结构」节。**范围切分**：
  - 本期做：进程壳（启动/退出/rebuild 接通）+ TaskEngine + KeepaliveLoop（唯一常驻循环）+ IntentReceiver（gRPC，E12）+ **copy 并发提交**（信号量窗口，见 TaskEngine 节）
  - 只留类骨架：ReleaseLoop、RetainLoop（不调用已落地的 move / remove / demote；retain 通道关闭，不登记）
  - 不做：链路利用率限速器（E15 剩余部分）、重发策略、多模型归属判定（多模型接入前置，已登记）、E13/E14 协议
- **E11 阶段计划**：
  1. 进程壳 + 状态恢复：Ledger 单线程 executor → 启动时 `rebuild()` 接通 → KeepaliveLoop（固定窗口，协程定时器）→ 优雅退出（协程取消 + abandon 处理）
  2. TaskEngine + flow/ops async 化：intent 占位入口 → `asyncio.Queue` + 前缀闸（默认 4，终态才还）→ 协程消费者直接调 async flow；copy 提交另过进程级提交信号量（返回即还）；KvOps 全方法 async 化 → 终态记账 → 超时处理（复用现有 abandon）
  3. 测试：并发多 intent 单测；重启端到端（杀进程 → rebuild → READY）；优雅退出回归；真机冒烟
  4. 后续 PR（接口演进）：KeySet + wait_ready 挪进 ops + `PrefetchError` → `FlowError`
- **E15（并行限速）**：并行提交已随 E11 落地（信号量窗口 + `--copy-submit-concurrency`）。提交前按一个目标段的剩余决定整批发不发，已经在本分支落地；它不代替 E15，也不做网卡采样。本节剩余 = 链路利用率感知的限速器（D1 §5），仍不做，接在同一个信号量上，不独立做

## 参考实现

- **mooncake 三条通道的代码依据**（均 @1fc27b6）：`rpc_service.cpp::RegisterRpcService`（client RPC 面 66 个注册方法，无 `ForAdmin` 系列）；`master_admin_service.cpp`（HTTP admin 面，main；0.3.11 在 `rpc_service.cpp` 内）；`store_c.h`（C 接口）；`store_py.cpp`（pybind 绑定，自封装 .so 的参照）；线协议：`rpc_service.h:8`（coro_rpc）、`rpc_types.h`（`YLT_REFL`）
- **UCM 可插拔 KVStore**（[`../docs/research/ucm/architecture.md`](../../docs/research/ucm/architecture.md)）与 **LMCache 多存储后端**（[`../docs/research/lmcache/sharing-and-backends.md`](../../docs/research/lmcache/sharing-and-backends.md)）：后端抽象同构。关键差异：它们的抽象在**数据面**（connector get/put），本架构 L3 在**管理面**（copy/pin/lease/remove 控制操作）——管理语义无跨后端天然对应物，故 capability 必须显式
- **LMCache coordinator**（D2 §1 完备性审计同表）：控制面对外 = 命令集——L1 IntentReceiver 对应其命令入口
- **Dynamo standalone indexer**（`3rdparty/dynamo/lib/kv-router/src/services/indexer/`）：独立进程 + 契约接口的组件形态参照；本架构是 kvcm 单进程内部结构，组件拓扑已定（kvcm 独立控制面、索引归 Router 侧，D1 §4）
