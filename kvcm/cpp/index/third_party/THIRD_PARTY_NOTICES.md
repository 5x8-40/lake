# Third-Party Single-Header Dependencies

All bundled headers under `kvcm/cpp/index/third_party/` are unmodified upstream MIT-licensed single-header releases, vendored so that both GitHub CI and offline/air-gapped Ascend Kunpeng 920 (`aarch64`) environments can build cleanly with only a C++17 compiler, CMake, and OpenSSL (`libssl-dev` / `openssl-devel`).

| Library | Path | Version | License | Upstream |
|---|---|---|---|---|
| `ankerl::unordered_dense` | `ankerl/unordered_dense.h` | `v4.5.0` | MIT | https://github.com/martinus/unordered_dense |
| `cpp-httplib` | `httplib.h` | `v0.18.3` | MIT | https://github.com/yhirose/cpp-httplib |
| `nlohmann/json` | `nlohmann/json.hpp` | `v3.11.3` | MIT | https://github.com/nlohmann/json |
