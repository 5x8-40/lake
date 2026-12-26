# KVCM 共享池管理面 C++ 前缀索引（`kvcm/cpp/index`）

面向 Router 选路的内存前缀命中索引服务（C++17 实现），负责回答候选实例在共享池中的逻辑块本地命中长度、池内可拼齐长度及缺失块区间。详细设计见 [`../../design/D8c-shared-pool-index.md`](../../design/D8c-shared-pool-index.md)。

## 代码结构

| 路径 | 职责 |
|---|---|
| `include/kvcm_index/types.h` | `Digest32`、状态枚举、`ClockRef`（`mutable std::atomic<uint8_t>`）、请求/统计结构体 |
| `include/kvcm_index/instance_directory.h`、`src/instance_directory.cpp` | `InstanceDirectory`（不可变快照、线程本地 `(dir_id, epoch)` 缓存、滑窗位图、墓碑与高水位持久化） |
| `include/kvcm_index/chunk_table.h`、`src/chunk_table.cpp` | 32 B `ChunkRow`（4 槽内联 + `unique_ptr<vector<uint32_t>>` 溢出回缩）、256 分桶哈希表、Clock 淘汰、负缓存保护与后台轮转清理 |
| `include/kvcm_index/hasher.h`、`src/hasher.cpp` | `VllmChainHasher`（vLLM 0.30.0 `pickle protocol 5` + OpenSSL EVP SHA-256） |
| `include/kvcm_index/index_engine.h`、`src/index_engine.cpp` | `IndexEngine`（内置 `layout_id -> ChunkTable` 映射、前缀查询引擎、4 个批量写删入口与后台 GC 调度） |
| `include/kvcm_index/http_server.h`、`src/http_server.cpp`、`src/main.cpp` | 多线程 HTTP/1.1 JSON 接口与服务入口 |
| `tests/test_kvcm_index.cpp`、`bench/kvcm_index_bench.cpp` | 单元/集成/哈希对拍测试与 100 万块性能基准测试 |

## 依赖说明

### 编译环境

- C++17 编译器（`g++ >= 9` 或 `clang++ >= 12`）、CMake `>= 3.16`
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
# Release 构建 + 单元/集成/vLLM 0.30.0 哈希对拍测试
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
  --host 0.0.0.0 --port 8080 --threads 16 --shards 256 \
  --high-water-path /var/lib/kvcm/inst_id_hw.txt
```

## 运行 100 万块基准测试

覆盖 100 万块内存占用（RSS）、1c–32c 读写吞吐与 P99 尾延迟、动态扩缩与实例重启 ABA 并发测试：

```bash
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --instances 8 \
  --blocks-per-req 32 --http-threads 32 \
  --duration-sec 4 --concurrencies 1,4,8,16,32 --mode all
```
