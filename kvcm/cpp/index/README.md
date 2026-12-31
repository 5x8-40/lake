# KVCM 共享池管理面 C++ 统一索引（`kvcm/cpp/index`）

面向 KVT 管理面决策与 Router 选路的内存统一索引服务（C++20 实现），内部采用 **2+3 结构**（2 个轻量元数据：`模型规格映射`、`实例目录`；3 张核心索引表：逻辑块状态表 `ChunkTable` 32 B/行、纯单键会话状态表 `SessionTable` 与块引用计数表 `BlockRefTable`），负责回答候选实例在共享池中的逻辑块命中长度、缺失块区间、可选会话亲和与 D8 主动生命周期快照，并在 `compact`、会话结束或 TTL 到期时精确产出零引用可回收提示（Hint）。详细设计见 [`../../design/D8c-shared-pool-index.md`](../../design/D8c-shared-pool-index.md)。

## 代码结构

| 路径 | 职责 |
|---|---|
| `include/kvcm_index/types.h` | `Digest32`、数字枚举（`PoolState`、`MediaMask`、`SessionState` 0..6）、`ClockRef`（`mutable std::atomic<uint8_t>`）、`ModelSpecConfig`、会话与块引用计数结构体 |
| `include/kvcm_index/instance_directory.h`、`src/instance_directory.cpp` | `InstanceDirectory`（写锁复制只读快照原子替换、线程本地缓存、滑窗位图、下线实例黑名单过期清理与最大实例编号高水位持久化） |
| `include/kvcm_index/chunk_table.h`、`src/chunk_table.cpp` | 32 B `ChunkRow`（4 槽内联 + `unique_ptr<vector<uint32_t>>` 溢出回缩）、256 分桶哈希表、Clock 淘汰、负缓存保护与后台轮转清理 |
| `include/kvcm_index/block_ref_table.h`、`src/block_ref_table.cpp` | 独立核心索引表 `BlockRefTable`（64 分桶 `(model_spec, chunk_hash) -> uint32_t ref_count`，归零清计数（冷块 0 B）· 发回收 Hint，配以有界零引用 Hint 队列与消费端二次复核） |
| `include/kvcm_index/session_table.h`、`src/session_table.cpp` | 同级独立 `SessionTable`（64 分桶、纯单键 `session_id` 透明查找、核心 7 项 + D8 `state`/`eta_ms`/`reuse_prob`、支持 `merge_prefix=false` 覆盖精确 diff 与 `merge_prefix=true` 仅对 `prefix_hashes` 并集追加且标量字段全量 upsert 语义、TTL 与 `ttl_sec=0` 零泄漏、Clock 淘汰与原子游标无写锁干净桶 GC） |
| `include/kvcm_index/hasher.h`、`src/hasher.cpp` | `VllmChainHasher`（vLLM 0.30.0 `pickle protocol 5` + OpenSSL EVP SHA-256） |
| `include/kvcm_index/index_engine.h`、`src/index_engine.cpp` | `IndexEngine`（内置 `model_spec -> ChunkTable` 映射、块与会话联合查询引擎、批量写删、会话 CRUD、零引用 Hint 队列消费与统一后台 GC 调度） |
| `include/kvcm_index/http_server.h`、`src/http_server.cpp`、`src/main.cpp` | 多线程 HTTP/1.1 JSON 接口（含 `/models/register` 继承启动 `model_defaults`、`/sessions/upsert` 支持 `merge_prefix` 且归零时返回 `zero_ref_model_spec`、`/sessions/drain_zero_ref` 返回 `{model_spec, digest, released_at_sec}`、`/blocks/ref_counts` 与目标态预留接口 `/batch_invalidate_instance`）及服务入口 |
| `tests/test_kvcm_index.cpp`、`bench/kvcm_index_bench.cpp` | 15 组单元/集成/哈希对拍/会话与块引用计数 TSan 压测，以及 100 万块 + 10 万会话性能基准测试 |

> **关于 `POST /batch_invalidate_instance`**：该端点为**目标态预留接口**（当前 KVCM 控制面尚未接通单实例读池失败上报通路，现状依赖全池 `removed` 事件、低频对账与 TTL 兜底）。

## 依赖说明

### 编译环境

- C++20 编译器（`g++ >= 12` 或 `clang++ >= 16`）、CMake `>= 3.16`
- OpenSSL 加密库（Debian/Ubuntu 安装 `libssl-dev`，openEuler/RHEL 安装 `openssl-devel`），自动启用 x86_64 SHA-NI 或 aarch64 ARMv8 Crypto 硬件指令

### 第三方依赖（Git Submodule）

`kvcm/cpp/index/third_party/` 下以 `git submodule` 锁定 3 个 MIT 许可单头文件库（与仓根 `3rdparty/` 独立）：

| 库 | Submodule 路径 | 头文件目录 | 锁定版本 | 许可 | 上游仓库 |
|---|---|---|---|---|---|
| `ankerl::unordered_dense` | `kvcm/cpp/index/third_party/unordered_dense` | `unordered_dense/include` | `v4.5.0` | MIT | https://github.com/martinus/unordered_dense |
| `cpp-httplib` | `kvcm/cpp/index/third_party/cpp-httplib` | `cpp-httplib` | `v0.18.3` | MIT | https://github.com/yhirose/cpp-httplib |
| `nlohmann/json` | `kvcm/cpp/index/third_party/json` | `json/single_include` | `v3.11.3` | MIT | https://github.com/nlohmann/json |

编译前按路径浅初始化这 3 个 submodule 即可（无需拉取仓根 `3rdparty/` 下的大型参考仓库）：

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
# Release 构建 + 15 组单元/集成/哈希对拍/会话与块引用计数测试
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-release -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/kvcm-index-release -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-release --output-on-failure

# AddressSanitizer + UndefinedBehaviorSanitizer
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-asan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DENABLE_ASAN=ON
cmake --build /tmp/kvcm-index-asan -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-asan --output-on-failure

# ThreadSanitizer
cmake -S kvcm/cpp/index -B /tmp/kvcm-index-tsan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DENABLE_TSAN=ON
cmake --build /tmp/kvcm-index-tsan -j"$(nproc)"
ctest --test-dir /tmp/kvcm-index-tsan --output-on-failure
```

## 启动服务

```bash
/tmp/kvcm-index-release/kvcm_index_server \
  --host 0.0.0.0 --port 8080 --threads 16 --shards 256 --kv-dtype bf16 \
  --session-shards 64 --max-sessions 100000 --session-ttl 3600 \
  --ref-shards 64 --max-zero-ref-queue 65536 \
  --high-water-path /var/lib/kvcm/inst_id_hw.txt
```

## 运行基准测试

覆盖 100 万块内存占用（RSS）、1c–32c 读写吞吐与 P99 尾延迟、动态扩缩与实例重启 ABA 并发测试，以及单键 `SessionTable` + `BlockRefTable` 10 万活跃会话内存与并发读写/压缩 diff/引用查询测试。Kunpeng 920 (`aarch64`，`g++ 12.3.1`) 纯 CPU 实机复测结果：100 万块 `ChunkTable` 净增 RSS `85.33 MiB`（`89.47 B/块`）、32c HTTP `/query_by_hash` `189,952 QPS`（P99 `0.207 ms`）；10 万单键活跃会话 + `BlockRefTable`（200,002 活跃引用块）净增 RSS `46.33 MiB`（`485.83 B/会话`）、32c HTTP `/sessions/get` `404,958 QPS`（P99 `0.111 ms`）、`/sessions/upsert` `330,242 QPS`（P99 `0.142 ms`）、`/query_by_hash+session` `167,322 QPS`（P99 `0.239 ms`）（完整实测表见 [`../../design/D8c-shared-pool-index.md`](../../design/D8c-shared-pool-index.md) §8）：

```bash
# 全量基准（块索引 + HTTP + 动态重启 ABA + 单键 SessionTable/BlockRefTable）
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --sessions 100000 --session-shards 64 \
  --instances 8 --blocks-per-req 32 --http-threads 32 \
  --duration-sec 4 --concurrencies 1,4,8,16,32 --mode all

# 单独运行单键 SessionTable + BlockRefTable 基准（独立进程可测纯净 RSS 净增）
/tmp/kvcm-index-release/kvcm_index_bench \
  --sessions 100000 --session-shards 64 --http-threads 32 \
  --duration-sec 2 --concurrencies 1,4,8,16,32 --mode session
```
