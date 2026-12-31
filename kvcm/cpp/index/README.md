# KVCM 共享池管理面 C++ 统一索引（`kvcm/cpp/index`）

面向 KVCM 管理面预测 TTFT 路由与缺段补拉的纯内存单实例索引服务（C++20 实现），一次查询联合返回 **L0 HBM（确认 + 2 秒在途推测）+ L1 本地/共享 DRAM + L2 二级介质（3FS / NoF / Mooncake 冷层）+ 节点实时遥测 + 前缀热度 + 可选会话亲和**，内置原生 `libzmq` 订阅器直接接收 vLLM / SGLang HBM KV 事件流。完整设计说明与仿真收益验收见 [`../../design/D8c-shared-pool-index.md`](../../design/D8c-shared-pool-index.md)。

## 代码结构

| 路径 | 职责 |
|---|---|
| `include/kvcm_index/types.h` | `Digest32`、枚举定义（`PoolState`、`MediaMask`、`SessionState`、`FetchSegmentSource`）、`FetchSegment`、`InstanceTelemetryView`、`PrefixHotnessView` 与三层查询结果结构体 |
| `include/kvcm_index/instance_directory.h`、`src/instance_directory.cpp` | `InstanceDirectory`（无锁写时复制快照、线程本地缓存、双单调编号 `inst_id` / `hbm_slot_id`、随机 `service_boot_id`、仅对被顶替旧号短期拉黑，零本地磁盘文件） |
| `include/kvcm_index/hbm_table.h`、`src/hbm_table.cpp` | 32 B `HbmRow`（L0 确认态 4 槽内联 + 溢出回缩 + 单槽 2 秒在途推测位）、256 分桶哈希表、Clock 淘汰与后台渐进清理 |
| `include/kvcm_index/chunk_table.h`、`src/chunk_table.cpp` | 32 B `ChunkRow`（L1 本地 DRAM 4 槽内联 + 溢出回缩 + L1 共享池状态 + L2 二级介质位图）、256 分桶哈希表、Clock 淘汰与后台渐进清理 |
| `include/kvcm_index/zmq_subscriber.h`、`src/zmq_subscriber.cpp` | 原生 ZMQ 订阅器（标准 `<zmq.h>` C API，兼容 `libzmq >= 4.3.4`；复用 `nlohmann::json::from_msgpack` 解析 3 帧消息；支持数组/字典双格式、GPU 过滤、64 位整数到 32 字节 SHA-256 双键 LRU 桥接、`publisher_id` 变更 O(1) 清 HBM 与运行时动态增删订阅） |
| `include/kvcm_index/telemetry_table.h`、`src/telemetry_table.cpp` | 无锁写时复制 `InstanceTelemetryTable`（`< 64 KiB`），记录排队 token、预估排队时延、HBM 与网卡出口占用，超 5 秒自动标 `stale` |
| `include/kvcm_index/hotness_sketch.h`、`src/hotness_sketch.cpp` | 固定 8 MiB `HotnessSketch`（4 行 4 位饱和计数器、无锁原子自增、300 秒周期右移半衰），输出前缀热度与最热块当前 DRAM 副本数 |
| `include/kvcm_index/session_table.h`、`src/session_table.cpp`、`block_ref_table.{h,cpp}` | 单键 `SessionTable`（64 分桶，支持 `merge_prefix` 覆盖/并集双语义）+ 纯事实实时计数 `BlockRefTable`（已移除旧版异步零引用事件队列） |
| `include/kvcm_index/hasher.h`、`src/hasher.cpp` | `VllmChainHasher`（vLLM 0.30.0 `pickle protocol 5` + OpenSSL EVP SHA-256）、`monotonic_now_ms()` 与 `generate_service_boot_id()` |
| `include/kvcm_index/index_engine.h`、`src/index_engine.cpp`、`http_server.{h,cpp}`、`main.cpp` | `IndexEngine` 三层统一查询与后台清理调度、多线程 HTTP/1.1 JSON 接口与服务入口 |
| `tests/test_kvcm_index.cpp`、`tests/tsan.supp`、`bench/kvcm_index_bench.cpp` | 9 组全量单测与端到端 ZMQ/TSan 压测套件，以及 100 万池块 + 10 万 HBM + 10 万会话 + ZMQ 解码性能基准 |

## 依赖说明

### 编译环境与系统依赖

- C++20 编译器（`g++ >= 12` 或 `clang++ >= 16`）、CMake `>= 3.16`、`pkg-config`
- OpenSSL 加密库（启用 x86_64 SHA-NI / aarch64 ARMv8 Crypto 硬件指令）
- ZeroMQ C 库 **`libzmq >= 4.3.4`**（默认开启 `-DKVCM_ENABLE_ZMQ=ON`，仅使用标准 `<zmq.h>` C API，不依赖 `4.3.5` 独有符号，也无需 `cppzmq` 或新增第三方 git submodule；若在无 `libzmq` 环境下仅验证核心表，可显式传 `-DKVCM_ENABLE_ZMQ=OFF` 关闭实时 ZMQ 订阅器）

**Ubuntu / Debian（如 GitHub Actions CI，`libzmq3-dev 4.3.5`）**：

```bash
sudo apt-get update
sudo apt-get install -y build-essential cmake pkg-config libssl-dev libzmq3-dev
```

**openEuler / HCE 3.0（如昇腾 Kunpeng 920 `aarch64` 实机，`openEuler-everything` 源直接提供 `zeromq-devel 4.3.4`）**：

```bash
dnf install -y gcc-c++ cmake pkgconf-pkg-config openssl-devel
dnf install -y --disablerepo="*" --enablerepo="openEuler-everything" zeromq-devel
```

### 第三方单头依赖（Git Submodule）

`kvcm/cpp/index/third_party/` 下以 `git submodule` 锁定 3 个 MIT 许可单头文件库（与仓根 `3rdparty/` 独立，本次未新增任何子模块）：

| 库 | Submodule 路径 | 锁定版本 | 许可 | 上游仓库 |
|---|---|---|---|---|
| `ankerl::unordered_dense` | `kvcm/cpp/index/third_party/unordered_dense` | `v4.5.0` | MIT | https://github.com/martinus/unordered_dense |
| `cpp-httplib` | `kvcm/cpp/index/third_party/cpp-httplib` | `v0.18.3` | MIT | https://github.com/yhirose/cpp-httplib |
| `nlohmann/json` | `kvcm/cpp/index/third_party/json` | `v3.11.3` | MIT | https://github.com/nlohmann/json |

编译前按路径浅初始化这 3 个 submodule 即可：

```bash
git submodule update --init --depth 1 \
  kvcm/cpp/index/third_party/unordered_dense \
  kvcm/cpp/index/third_party/cpp-httplib \
  kvcm/cpp/index/third_party/json
```

如需优先使用系统安装的 `nlohmann_json`，可在 CMake 配置时附加 `-DKVCM_USE_SYSTEM_DEPS=ON`。

## 编译与测试

支持 `x86_64` 与昇腾 Kunpeng 920 `aarch64`：

```bash
# 1. Release 构建 + 9 组单元/端到端 ZMQ/并发测试（默认开启 KVCM_ENABLE_ZMQ=ON）
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/kvcm-index-release -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-release --output-on-failure

# 2. 验证无 libzmq 回退构建（仅关闭实时 ZMQ 订阅线程，msgpack 解码器与 HTTP 接口仍可用）
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-nozmq -DCMAKE_BUILD_TYPE=Release -DKVCM_ENABLE_ZMQ=OFF
cmake --build /tmp/kvcm-index-nozmq -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-nozmq --output-on-failure

# 3. AddressSanitizer + UndefinedBehaviorSanitizer
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-asan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DENABLE_ASAN=ON
cmake --build /tmp/kvcm-index-asan -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-asan --output-on-failure

# 4. ThreadSanitizer（tests/tsan.supp 屏蔽未插桩系统 libzmq 内部锁自由队列误报）
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-tsan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DENABLE_TSAN=ON
cmake --build /tmp/kvcm-index-tsan -j"$(nproc)"
TSAN_OPTIONS="suppressions=$(pwd)/kvcm/cpp/index/tests/tsan.supp" \
  ctest --test-dir /tmp/kvcm-index-tsan --output-on-failure
```

## 启动服务

纯内存单实例运行，不再需要任何本地磁盘路径参数；支持启动时通过可重复参数 `--zmq-sub` 接入推理引擎 HBM 事件流：

```bash
/tmp/kvcm-index-release/kvcm_index_server \
  --host 0.0.0.0 --port 8080 --threads 16 \
  --shards 256 --block-size 128 --kv-dtype bf16 \
  --max-chunks 0 --max-hbm-chunks 0 \
  --session-shards 64 --max-sessions 100000 --session-ttl 3600 \
  --ref-shards 64 --replaced-blacklist-ttl 300 \
  --telemetry-stale-ms 5000 \
  --hotness-bytes 8388608 --hotness-halflife 300 \
  --zmq-sub "tcp://10.0.0.11:5557|qwen3-v1-b128-bf16|prefill-0|kv." \
  --gc-interval-ms 50 --gc-batch 64
```

## 运行基准测试与实测成本账单

4 vCPU Intel Xeon `x86_64`（`g++ 13.3.0`，Release）实测基线（100 万池块 + 10 万 HBM + 10 万会话 + 8 MiB 热度草图 + 遥测 + ZMQ 解码）：
- **常驻内存（RSS）**：合计 `~137.5 MiB`（`ChunkTable` `81.84 MiB` / `85.82 B/块` + `HbmTable` `7.23 MiB` / `75.79 B/块` + `HotnessSketch` 固定 `8.00 MiB` + `SessionTable & BlockRefTable` `40.43 MiB` / `423.98 B/会话` + `InstanceTelemetryTable` `< 0.06 MiB`）。
- **三层全开查询吞吐（32 块 = 4,096 token，8 候选实例，零错误）**：进程内 `query_by_hash` 单并发 `160,127 QPS`（P99 `0.006 ms`）、4 并发 `196,767 QPS`（P99 `0.027 ms`）；HTTP `/query_by_hash` 4 并发 `26,441 QPS`（P99 `0.166 ms`）；HTTP `/hbm/events`（32 块/批）4 并发 `57,172 req/s`（`183 万块/秒`）。
- **ZMQ 解码入表吞吐（单线程，16 块/批 msgpack）**：`130,880 批/秒`（`209.4 万块/秒`，`7.64 µs/批`）。
- **动态重启与扩缩压测**：`413,208` 次查询、`45,528` 次过期写拦截、`0` 违规、`4,096` 溢出块 100% 自动回缩内联。

```bash
# 全量基准（三层块索引 + 遥测 + 热度 + HTTP + 动态重启 + 会话 + ZMQ 解码）
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --hbm-chunks 100000 --shards 256 \
  --sessions 100000 --session-shards 64 \
  --instances 8 --blocks-per-req 32 --http-threads 16 \
  --duration-sec 3 --concurrencies 1,4,8 --mode all

# 单独压测 ZMQ msgpack 解码 + HbmTable 写入
/tmp/kvcm-index-release/kvcm_index_bench --duration-sec 3 --mode zmq
```
