# KVCM C++ Shared-Pool Index (`kvcm/cpp/index`)

Commercial-grade, de-sharded, three-table management-plane KV prefix index written in C++17 (aligned with Alibaba Tair KVCM's flat sharded table + inline/overflow compaction + zero-reverse-index background CAS GC design).

## Dependencies

- C++17 compiler (`g++ >= 9` or `clang++ >= 12`), CMake `>= 3.16`
- OpenSSL crypto (`libssl-dev` on Debian/Ubuntu or `openssl-devel` on openEuler/RHEL) — automatically uses SHA-NI (`x86_64`) or ARMv8 Crypto Extensions (`aarch64` / Kunpeng 920)
- Three MIT header-only `git submodule`s pinned under `kvcm/cpp/index/third_party/`:
  - `unordered_dense` (`v4.5.0`)
  - `cpp-httplib` (`v0.18.3`)
  - `json` (`v3.11.3`)

Initialize only these three lightweight submodules before building (no need to pull large reference repos under root `3rdparty/`):

```bash
git submodule update --init --depth 1 \
  kvcm/cpp/index/third_party/unordered_dense \
  kvcm/cpp/index/third_party/cpp-httplib \
  kvcm/cpp/index/third_party/json
```

Pass `-DKVCM_USE_SYSTEM_DEPS=ON` to prefer system `nlohmann_json`.

## Build & Test (x86_64 and Kunpeng 920 aarch64)

```bash
# Release build + unit/integration/vLLM-0.30.0 parity tests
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

## Run Server

```bash
/tmp/kvcm-index-release/kvcm_index_server \
  --host 0.0.0.0 --port 8080 --threads 16 --shards 256 \
  --high-water-path /var/lib/kvcm/inst_id_hw.txt
```

## Run 1M-Chunk Benchmark (RSS + 1c..32c Read/Write QPS/P99 + ABA Churn)

```bash
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --instances 8 \
  --blocks-per-req 32 --http-threads 32 \
  --duration-sec 4 --concurrencies 1,4,8,16,32 --mode all
```
