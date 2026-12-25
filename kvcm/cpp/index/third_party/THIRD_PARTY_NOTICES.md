# Third-Party Dependencies (Git Submodules)

All third-party header-only dependencies under `kvcm/cpp/index/third_party/` are pinned upstream MIT-licensed repositories managed via `git submodule`.

Initialize only these three lightweight submodules (without pulling large reference repos under root `3rdparty/`):

```bash
git submodule update --init --depth 1 \
  kvcm/cpp/index/third_party/unordered_dense \
  kvcm/cpp/index/third_party/cpp-httplib \
  kvcm/cpp/index/third_party/json
```

| Library | Submodule Path | Header Include Dir | Pinned Tag | License | Upstream |
|---|---|---|---|---|---|
| `ankerl::unordered_dense` | `kvcm/cpp/index/third_party/unordered_dense` | `unordered_dense/include` | `v4.5.0` | MIT | https://github.com/martinus/unordered_dense |
| `cpp-httplib` | `kvcm/cpp/index/third_party/cpp-httplib` | `cpp-httplib` | `v0.18.3` | MIT | https://github.com/yhirose/cpp-httplib |
| `nlohmann/json` | `kvcm/cpp/index/third_party/json` | `json/single_include` | `v3.11.3` | MIT | https://github.com/nlohmann/json |
