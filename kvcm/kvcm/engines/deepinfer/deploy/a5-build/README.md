# Ascend A5 (950DT) DeepInfer 源码编译与上机手册

本目录提供面向 **昇腾 A5（Ascend 950DT / `dav-3510`）+ CANN 9.3 + Python 3.12** 的 [`deepseek-ai/DeepInfer`](https://github.com/deepseek-ai/DeepInfer/tree/68f0edbe7f273b2465303b014a5b763b0d3643df)（基线 `68f0edbe`）可复现源码编译工具包，与双池 Mooncake DRAM 适配设计（见 [`../../DESIGN.md`](../../DESIGN.md)）对齐；8 卡 A5 真机评估报告与冷启动 Runbook 见 [`../../EVAL_A5.md`](../../EVAL_A5.md)。

> **重要边界**：本工具包用于离线准备与 A5 真机上机执行，**不修改系统 `libstdc++` 头文件**、**不修改 CANN 安装目录**、**不静默吞错**；所有补丁均可独立开关、预检（`--check`）与回滚（`--reverse`）。镜像存在不代表宿主驱动、CANN/HIXL 动态库与 NPU wheel 的 ABI 已验证，最终组合须在目标 A5 机器上完成实机核验并记录镜像 digest。

## 目录结构

```text
a5-build/
├── Dockerfile                                    # CANN 9.3 + GCC>=13 + 独立 Py3.12 venv + Mooncake NPU 镜像
├── build_deepinfer_a5.sh                         # 干净 venv 源码编译总控脚本（支持 --dry-run）
├── apply_patches.sh                              # 4 项补丁的可开关、预检、落盘 manifest 与回滚管理器
├── env_a5_jit.sh                                 # 编译期与运行期 DeepGEMM JIT 环境变量导出（source 使用）
├── preflight_check.sh                            # A5 上机预检（aarch64/CANN 9.3/GCC>=13/Py3.12/triton/mooncake/内存磁盘，支持 --mock）
├── compat/
│   ├── bisheng_stl_pair_shim.h                   # Bisheng (Clang 15.0.5) + GCC 13/14 C++20 stl_pair.h 兼容头
│   └── bisheng-wrapper.sh                        # 编译期 bisheng 包装器（注入 --gcc-toolchain 与 -include shim.h）
└── patches/
    ├── 01-deepgemm-bisheng-jit-env.patch         # DeepGEMM-Ascend JIT 读取 DG_BISHENG_* 环境变量
    ├── 02-shmem-lld-glibc-private.patch          # scripts/build_shmem.sh 修复 ld.lld __tunable_is_initialized@GLIBC_PRIVATE
    ├── 03-deepgemm-950dt-ai-cores.patch          # Ascend 950DT 28 核 / 32 核切换与 Mega mHC CoreGeometry
    └── 04-build-scripts-strict-wheel-dir.patch   # 绝对路径 WHEEL_DIR + 去掉 build.sh 内 set +e 吞错
```

---

## 1. 基础镜像选型与 `vllm-ascend:v0.34.0rc1-a5` 避坑指南

### 路径 A（推荐）：纯 CANN 9.3 基础镜像自建

使用本目录 `Dockerfile`，默认基于与 `vllm-ascend:v0.34.0rc1-a5` 同源的纯净 CANN 9.3.0 SWR 镜像，也可切换至 Ascend 官方 beta devel 镜像：

```bash
# 选项 1（默认）：SWR CANN 9.3.0（推荐，与 vllm-ascend Dockerfile.a5 同底包，但无 vLLM 依赖污染）
docker build -f Dockerfile \
  --build-arg BASE_IMAGE=swr.cn-north-12.myhuaweicloud.com/atlas_inference/cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12 \
  -t lake/deepinfer-a5:cann9.3 .

# 选项 2：Ascend 官方 beta devel 镜像（注意它是 beta，非相同构建，须单独核验驱动与 HIXL ABI）
docker build -f Dockerfile \
  --build-arg BASE_IMAGE=quay.io/ascend/cann:9.3.0-beta.1-950-ubuntu22.04-py3.12-devel \
  -t lake/deepinfer-a5:cann9.3-beta .
```

如需在镜像构建阶段直接编入 DeepInfer（默认 `BUILD_DEEPINFER_IN_IMAGE=0`，建议上机后在容器内按目标机 AI 核数编译）：

```bash
docker build -f Dockerfile \
  --build-arg BUILD_DEEPINFER_IN_IMAGE=1 \
  --build-arg A5_AI_CORES=28 \
  -t lake/deepinfer-a5:cann9.3-28core .
```

### 路径 B：从 `quay.io/ascend/vllm-ascend:v0.34.0rc1-a5` 起步如何避开三类冲突

[`DESIGN.md`](../../DESIGN.md) §1.1 约定先用 `quay.io/ascend/vllm-ascend:v0.34.0rc1-a5` 做 A5 驱动与 Mooncake 对照冒烟。**不要**直接在该镜像的系统 Python 中裸跑 DeepInfer `./build.sh`，其 `Dockerfile.a5` 存在三处硬冲突：

| 冲突点 | `vllm-ascend:v0.34.0rc1-a5` 现状 | DeepInfer `68f0edbe` 要求 | 规避步骤 |
|---|---|---|---|
| **GCC 11** | Ubuntu 22.04 默认 `gcc`/`g++` 11，缺 C++20 `std::format` | GCC ≥ 13（`libstdc++` 13/14） | 容器内安装 `gcc-13 g++-13 libstdc++-13-dev`（或 `gcc-toolset-14`），配置 `update-alternatives` 并设 `DG_BISHENG_GCC_TOOLCHAIN` |
| **triton 被卸载** | `Dockerfile.a5` 显式执行 `pip uninstall -y triton` | `DeepSelect/setup.py` 编译期 `import triton`，`requirements-ascend.txt` 锁定 `triton==3.7.1` | 切入独立 venv 后由 `build_deepinfer_a5.sh` 按 `requirements-ascend.txt` 安装 `triton==3.7.1` |
| **torch / torch-npu 冲突** | 系统 site-packages 随 vLLM v0.34.0 绑定其他版本 `torch`/`torch-npu` 与 `apache-tvm-ffi==0.1.12` | `requirements-ascend.txt` 锁定 `torch==2.13.0+cpu`、`torch-npu==2.13.0`、`tilelang==0.1.15` | 用 `python3.12 -m venv /opt/deepinfer-venv`（**不加** `--system-site-packages`）彻底隔离系统包，再在 venv 内显式安装 `mooncake-transfer-engine-npu==0.3.14.post1` |

在已启动的 `vllm-ascend:v0.34.0rc1-a5` 容器内直接切干净 venv 构建的最小步骤：

```bash
# 1) 补齐 GCC 13（不改系统头文件）
apt-get update && apt-get install -y software-properties-common python3.12-venv
add-apt-repository -y ppa:ubuntu-toolchain-r/test && apt-get update
apt-get install -y gcc-13 g++-13 libstdc++-13-dev
update-alternatives --install /usr/bin/gcc gcc /usr/bin/gcc-13 100 \
  --slave /usr/bin/g++ g++ /usr/bin/g++-13

# 2) 加载 CANN 9.3 环境
source /usr/local/Ascend/cann/set_env.sh 2>/dev/null || source /usr/local/Ascend/ascend-toolkit/set_env.sh

# 3) 先做预检（--pre-venv 模式在建 venv 前把尚未安装的 triton/mooncake 标为 WARN）
bash preflight_check.sh --pre-venv

# 4) 在独立 /opt/deepinfer-venv 中编译（先 --dry-run 审核，再去掉 --dry-run 执行）
bash build_deepinfer_a5.sh --venv /opt/deepinfer-venv --ai-cores 32 --dry-run
```

---

## 2. 4 个高频编译坑与可开关补丁清单

所有补丁均由 `apply_patches.sh` 统一管理。`--apply` 会先对全部启用的补丁做事务性 `git apply --check`，任一冲突立即中止且不改写任何文件；应用完成后写入 `.lake-a5-patches.manifest`（含各补丁 SHA-256 与核数配置）便于审计。

| # | 高频坑点与根因 | 对应产物 | 开关参数 |
|---|---|---|---|
| **1** | **`bisheng`（Clang 15.0.5）+ GCC 13/14 `libstdc++` C++20 冲突**：① `<bits/stl_pair.h>` 报 `class member cannot be redeclared`；② `DeepSelect/setup.py` 硬设 `CC=CXX=bisheng` 拾取旧 `libstdc++` 报缺 `std::format`；③ 运行期 DeepGEMM JIT 直调 `$ASCEND_HOME_PATH/bin/bisheng`（不走 `PATH`），绕过编译期 wrapper | `compat/bisheng_stl_pair_shim.h`<br>`compat/bisheng-wrapper.sh`<br>`patches/01-deepgemm-bisheng-jit-env.patch`<br>`env_a5_jit.sh` | `--disable-bisheng-wrapper`<br>`--disable-bisheng-jit-patch` |
| **2** | **`scripts/build_shmem.sh` 链接失败**：CANN `9.3.0-beta.1` + 较新 glibc 下 CMake 检测 `bisheng` 触发 `ld.lld: undefined reference due to --no-allow-shlib-undefined: __tunable_is_initialized@GLIBC_PRIVATE`；且脚本默认在线克隆 `hicann/shmem` 与 `nlohmann/json` | `patches/02-shmem-lld-glibc-private.patch`（同时设置 `LDFLAGS` 与单 token `COMPILE_OPTIONS` 传给 `hicann/shmem/setup.py`，并支持 `SHMEM_LINKER_FIX_FLAGS` / `SHMEM_GIT_URL` / `JSON_GIT_URL` 覆盖） | `--disable-shmem-lld-patch`<br>或 `SHMEM_LINKER_FIX_FLAGS=""` |
| **3** | **Ascend 950DT 28 核 / 32 核差异**：上游 `DeepGEMM-Ascend` 硬编码 `kNumAICores = 32` 与 `kNumKSplits = 8`，28 核 950DT 会触发 `static_assert` 或运行期断言 | `patches/03-deepgemm-950dt-ai-cores.patch`（参数化 `DEEP_GEMM_NUM_AI_CORES` + Mega mHC `CoreGeometry` 支持 28/32/36 核） | `--ai-cores 32`（默认，不打此补丁）<br>`--ai-cores 28`（自动启用）<br>`--enable-core-patch` / `--disable-core-patch` |
| **4** | **`WHEEL_DIR` 相对路径与 `set +e` 吞错**：`scripts/build_vendor.sh` 进入各 vendor 子目录后把相对 `WHEEL_DIR` 写散；`scripts/build.sh` 内 `set +e` 掩盖 `.so` 软链失败（对应上游 PR #322 / #323） | `patches/04-build-scripts-strict-wheel-dir.patch`<br>+ `build_deepinfer_a5.sh` 入口绝对化 `WHEEL_DIR` + `set -euo pipefail` + 强制 `import` 核验 | `--disable-build-strict-patch` |

> **28 核 950DT 补充说明**：通过 `cat $ASCEND_HOME_PATH/*-linux/data/platform_config/Ascend950*.ini | grep ai_core_cnt` 确认目标机核数。若是 28 核机型，除开启 `--ai-cores 28`（覆盖 `DeepGEMM-Ascend` 的 `kNumAICores` 与 `Mega mHC`）外，运行全模型时如遇到上游 FlashMLA / MegaMoE 32 核假设限制，需按真机实测决定是否回退普通 DeepEP + grouped GEMM 或补充对应算子补丁。

---

## 3. A5 真机上机标准流程

### Step 1：确认环境与运行预检

```bash
# 加载 CANN 9.3
source /usr/local/Ascend/cann/set_env.sh 2>/dev/null || source /usr/local/Ascend/ascend-toolkit/set_env.sh

# 建 venv 前预检（检查 aarch64、CANN 9.3、GCC>=13、Py3.12、RAM、磁盘与 AI 核数）
bash preflight_check.sh --pre-venv

# CI / 无卡机器上验证预检脚本自身逻辑
bash preflight_check.sh --mock
bash preflight_check.sh --mock --json
```

### Step 2：先 `--dry-run` 审计计划，再执行编译

```bash
# 1) 审计完整构建计划（检查绝对 WHEEL_DIR、核数与补丁开关）
bash build_deepinfer_a5.sh \
  --repo /workspace/DeepInfer \
  --venv /opt/deepinfer-venv \
  --wheel-dir /workspace/wheels/deepinfer-a5 \
  --ai-cores 32 \
  --dry-run

# 2) 实际编译（28 核 950DT 把 --ai-cores 改为 28）
bash build_deepinfer_a5.sh \
  --repo /workspace/DeepInfer \
  --venv /opt/deepinfer-venv \
  --wheel-dir /workspace/wheels/deepinfer-a5 \
  --ai-cores 32
```

离线 / 受限网络环境下，如无法直连 GitHub 拉取 `cann-shmem` 依赖，可在运行前覆盖镜像地址：

```bash
export SHMEM_GIT_URL="https://<internal-mirror>/hicann/shmem.git"
export JSON_GIT_URL="https://<internal-mirror>/nlohmann/json.git"
```

### Step 3：编译后严格预检与导入验证

```bash
# 启用 venv + 导出运行期 JIT 环境变量（必须 source，切勿省略）
source /opt/deepinfer-venv/bin/activate
source env_a5_jit.sh

# 严格模式预检（核对 triton==3.7.1 与 mooncake-transfer-engine-npu==0.3.14.post1）
bash preflight_check.sh --python /opt/deepinfer-venv/bin/python

# 核查补丁审计清单
cat /workspace/DeepInfer/.lake-a5-patches.manifest
bash apply_patches.sh --repo /workspace/DeepInfer --status
```

### Step 4：无外部缓存基线冒烟（按 `DESIGN.md` §7 顺序）

```bash
cd /workspace/DeepInfer
# 单卡 TileLang / NPU 冒烟
pytest deepinfer/model_executor/layers/tilelang_ops/swa_index.py
```

---

## 4. 常见故障速查

| 现象 | 原因与处理 |
|---|---|
| `ld.lld: undefined reference ... __tunable_is_initialized@GLIBC_PRIVATE` | 确认 `02-shmem-lld` 补丁已应用；若默认 `-Wl,--allow-shlib-undefined` 在特定 glibc 上仍报错，可切换 `SHMEM_LINKER_FIX_FLAGS=-fuse-ld=bfd` 重试 |
| 编译通过，但首次推理 JIT 仍报 `stl_pair.h` 或 `no member named 'format'` | 推理启动前未 `source env_a5_jit.sh`（或未启用 `01-bisheng-jit` 补丁），导致 DeepJIT 直调 `$ASCEND_HOME_PATH/bin/bisheng` 时缺少 `DG_BISHENG_GCC_TOOLCHAIN` 与 `DG_BISHENG_COMPAT_INCLUDE` |
| 首次运行卡在编译超过 20 分钟 | 首次 DeepGEMM / TileLang 冷缓存 JIT 编译耗时较长，观察日志是否继续推进并保留 JIT 缓存目录 |
| KV Cache 分配失败或 8 卡通信异常 | 检查宿主 `/dev/uburma`、`/dev/ummu` 挂载、1 GiB HBM 大页池余量（`ACL_HBM_MEM_HUGE1G`）与本机 `/etc/hccl_rootinfo.json` |
| 8 卡模型加载期 OOM | 参考 DeepInfer PR #296 检查 Engram 加载期双倍拷贝问题，确认宿主内存与 `/dev/shm` 余量 |
| `apply_patches.sh` 报 `CONFLICT` | 说明 DeepInfer 或 `DeepGEMM-Ascend` commit 已偏离基线 `68f0edbe` / `fd5d22d8`；`apply_patches.sh` 已阻止写入，请对照 `git status` 与补丁 diff 人工对齐，切勿强制忽略 |
