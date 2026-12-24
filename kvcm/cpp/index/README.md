# KVCM C++ Shared-Pool Index (`kvcm/cpp/index`)

Commercial-grade, de-sharded, three-table management-plane KV prefix index written in C++17 (aligned with Alibaba Tair KVCM's flat sharded table + inline/overflow compaction + zero-reverse-index background CAS GC design).

## Dependencies

- C++17 compiler (`g++ >= 9` or `clang++ >= 12`), CMake `>= 3.16`
- OpenSSL crypto (`libssl-dev` on Debian/Ubuntu or `openssl-devel` on openEuler/RHEL) — automatically uses SHA-NI (`x86_64`) or ARMv8 Crypto Extensions (`aarch64` / Kunpeng 920)
- `ankerl::unordered_dense` (`v4.5.0`), `cpp-httplib` (`v0.18.3`), and `nlohmann/json` (`v3.11.3`) are vendored under `third_party/` (MIT license) for 100% offline builds on Kunpeng 920 (`aarch64`) and deterministic CI. Pass `-DKVCM_USE_SYSTEM_DEPS=ON` to prefer system `nlohmann_json`.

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

## Run 1M-Chunk Benchmark (RSS + 1c/4c/8c/16c QPS/P99 + ABA Churn)

```bash
/tmp/kvcm-index-release/kvcm_index_bench \
  --chunks 1000000 --shards 256 --instances 8 \
  --blocks-per-req 32 --http-threads 16 \
  --duration-sec 5 --concurrencies 1,4,8,16 --mode all
```
