"""Phase 1D Ascend A5 DeepInfer 构建脚本、补丁包与预检脚本静态/行为测试。

无 NPU、无网络依赖，随 CI 与本地 pytest 立即运行：
  1. 目录交付完整性、shell 语法（bash -n）与 shellcheck（可用时）
  2. Dockerfile 与 bisheng_stl_pair_shim.h 静态契约审计
  3. bisheng-wrapper.sh 在模拟 bisheng 下的参数注入与防递归行为
  4. env_a5_jit.sh source 导出与不泄漏 set -e 约束
  5. apply_patches.sh 对 4 个补丁（匹配 DeepInfer@68f0edbe / DeepGEMM-Ascend@fd5d22d8）
     的 --check / --apply / 幂等 / --reverse / 开关 / 冲突拦截及补丁后脚本行为
  6. build_deepinfer_a5.sh --dry-run 计划、WHEEL_DIR 绝对化与非法参数拦截
  7. preflight_check.sh --mock 全通过与逐项失败门禁
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke

REPO_ROOT = Path(__file__).resolve().parents[4]
KIT_DIR = (
    REPO_ROOT
    / "kvcm"
    / "kvcm"
    / "engines"
    / "deepinfer"
    / "deploy"
    / "a5-build"
)

SHELL_SCRIPTS = [
    KIT_DIR / "apply_patches.sh",
    KIT_DIR / "build_deepinfer_a5.sh",
    KIT_DIR / "env_a5_jit.sh",
    KIT_DIR / "preflight_check.sh",
    KIT_DIR / "compat" / "bisheng-wrapper.sh",
]

PATCH_FILES = [
    KIT_DIR / "patches" / "01-deepgemm-bisheng-jit-env.patch",
    KIT_DIR / "patches" / "02-shmem-lld-glibc-private.patch",
    KIT_DIR / "patches" / "03-deepgemm-950dt-ai-cores.patch",
    KIT_DIR / "patches" / "04-build-scripts-strict-wheel-dir.patch",
]


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. 交付完整性、语法与 shellcheck 静态检查
# ---------------------------------------------------------------------------


def test_kit_layout_and_permissions() -> None:
    expected = [
        KIT_DIR / "Dockerfile",
        KIT_DIR / "README.md",
        KIT_DIR / "compat" / "bisheng_stl_pair_shim.h",
        *SHELL_SCRIPTS,
        *PATCH_FILES,
    ]
    for path in expected:
        assert path.is_file(), f"missing deliverable: {path}"
    for script in SHELL_SCRIPTS:
        mode = script.stat().st_mode
        assert mode & stat.S_IXUSR, f"script is not executable: {script}"
        first_line = script.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "#!/usr/bin/env bash", f"bad shebang in {script}"


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda p: p.name)
def test_bash_syntax(script: Path) -> None:
    res = _run(["bash", "-n", str(script)])
    assert res.returncode == 0, f"bash -n failed for {script}:\n{res.stderr}"


@pytest.mark.parametrize("script", SHELL_SCRIPTS, ids=lambda p: p.name)
def test_shellcheck_if_available(script: Path) -> None:
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    res = _run(["shellcheck", "-x", "-S", "warning", str(script)], cwd=KIT_DIR)
    assert res.returncode == 0, f"shellcheck failed for {script}:\n{res.stdout}\n{res.stderr}"


# ---------------------------------------------------------------------------
# 2. Dockerfile、shim.h 与 README 静态审计
# ---------------------------------------------------------------------------


def test_dockerfile_pins_cann93_gcc13_venv_and_mooncake() -> None:
    text = (KIT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "cann:9.3.0_20261128161700-950-ubuntu22.04-py3.12" in text
    assert "quay.io/ascend/cann:9.3.0-beta.1-950-ubuntu22.04-py3.12-devel" in text
    assert "ARG GCC_VERSION=13" in text
    assert "python3.12 -m venv" in text
    assert "mooncake-transfer-engine-npu==${MOONCAKE_NPU_VERSION}" in text
    assert "ARG MOONCAKE_NPU_VERSION=0.3.14.post1" in text
    assert "DG_BISHENG_COMPAT_INCLUDE=/opt/lake-a5-build/compat/bisheng_stl_pair_shim.h" in text
    assert "TASK_QUEUE_ENABLE=0" in text
    assert "/usr/include/c++" not in text, "must not mutate system libstdc++ headers"


def test_bisheng_shim_header_guards_and_pragma() -> None:
    text = (KIT_DIR / "compat" / "bisheng_stl_pair_shim.h").read_text(encoding="utf-8")
    assert "__cplusplus >= 202002L" in text
    assert "defined(__clang__)" in text
    assert 'pragma push_macro("__cpp_concepts")' in text
    assert "define __cpp_concepts 0" in text
    assert "include <utility>" in text
    assert 'pragma pop_macro("__cpp_concepts")' in text


def test_readme_documents_vllm_ascend_conflicts_and_has_no_3rdparty_links() -> None:
    text = (KIT_DIR / "README.md").read_text(encoding="utf-8")
    for needle in (
        "vllm-ascend:v0.34.0rc1-a5",
        "GCC 11",
        "triton",
        "0.3.14.post1",
        "DG_BISHENG_GCC_TOOLCHAIN",
        "DG_BISHENG_COMPAT_INCLUDE",
        "__tunable_is_initialized@GLIBC_PRIVATE",
        "--ai-cores 28",
        "WHEEL_DIR",
        "preflight_check.sh --mock",
    ):
        assert needle in text, f"README.md missing expected topic: {needle}"
    assert "](3rdparty/" not in text and "../3rdparty/" not in text


# ---------------------------------------------------------------------------
# 3. bisheng-wrapper.sh 行为测试（fake bisheng）
# ---------------------------------------------------------------------------


def test_bisheng_wrapper_injection_and_guards(tmp_path: Path) -> None:
    fake_bin = tmp_path / "real-cann" / "bin"
    fake_bin.mkdir(parents=True)
    fake_bisheng = fake_bin / "bisheng"
    fake_bisheng.write_text(
        "#!/usr/bin/env bash\nprintf 'ARGS:'\nprintf ' [%s]' \"$@\"\nprintf '\\n'\n",
        encoding="utf-8",
    )
    fake_bisheng.chmod(0o755)

    wrap_dir = tmp_path / "wrap-bin"
    wrap_dir.mkdir()
    os.symlink(KIT_DIR / "compat" / "bisheng-wrapper.sh", wrap_dir / "bisheng")

    shim = KIT_DIR / "compat" / "bisheng_stl_pair_shim.h"
    env = os.environ.copy()
    env.update(
        PATH=f"{wrap_dir}:{fake_bin}:{env['PATH']}",
        ASCEND_HOME_PATH=str(tmp_path / "real-cann"),
        LAKE_BISHENG_GCC_TOOLCHAIN="/opt/gcc-14",
        LAKE_BISHENG_SHIM_H=str(shim),
        LAKE_BISHENG_ALLOW_SHLIB_UNDEFINED="1",
    )

    # 1) --version 透传不注入任何额外 flag
    r_ver = _run(["bisheng", "--version"], env=env)
    assert r_ver.returncode == 0, r_ver.stderr
    assert r_ver.stdout.strip() == "ARGS: [--version]"

    # 2) .asc C++20 编译：注入 --gcc-toolchain 与 -include shim.h，不注入链接器 flag
    r_asc = _run(["bisheng", "-c", "-std=c++20", "kernel.asc", "-o", "kernel.o"], env=env)
    assert r_asc.returncode == 0, r_asc.stderr
    assert "[--gcc-toolchain=/opt/gcc-14]" in r_asc.stdout
    assert f"[-include] [{shim}]" in r_asc.stdout
    assert "--allow-shlib-undefined" not in r_asc.stdout

    # 3) 纯 C 编译（-xc / .c）：不注入 C++20 shim.h
    r_c = _run(["bisheng", "-c", "-xc", "probe.c", "-o", "probe.o"], env=env)
    assert r_c.returncode == 0, r_c.stderr
    assert "-include" not in r_c.stdout
    assert "[--gcc-toolchain=/opt/gcc-14]" in r_c.stdout

    # 4) 纯链接（-shared foo.o）：不注入 -include，注入 -Wl,--allow-shlib-undefined
    r_link = _run(["bisheng", "-shared", "foo.o", "-o", "libfoo.so"], env=env)
    assert r_link.returncode == 0, r_link.stderr
    assert "-include" not in r_link.stdout
    assert "[-Wl,--allow-shlib-undefined]" in r_link.stdout

    # 5) 28 核宏注入开关
    env_28 = env.copy()
    env_28.update(LAKE_BISHENG_INJECT_AI_CORES="1", A5_AI_CORES="28")
    r_28 = _run(["bisheng", "-c", "kernel.asc", "-o", "kernel.o"], env=env_28)
    assert r_28.returncode == 0, r_28.stderr
    assert "[-DDEEP_GEMM_NUM_AI_CORES=28]" in r_28.stdout


# ---------------------------------------------------------------------------
# 4. env_a5_jit.sh 行为测试（source 不泄漏 set -e，导出变量准确）
# ---------------------------------------------------------------------------


def test_env_a5_jit_exports_and_no_errexit_leak() -> None:
    cmd = (
        f'export DG_BISHENG_GCC_TOOLCHAIN=/usr && '
        f'source "{KIT_DIR / "env_a5_jit.sh"}" --ai-cores 28 --quiet && '
        'printf "OPTS=%s\\nACC=%s\\nCORES=%s\\nSHIM=%s\\nEXTRA=%s\\nTQ=%s\\n" '
        '"$-" "$DEEPINFER_ACCELERATOR" "$A5_AI_CORES" '
        '"$DG_BISHENG_COMPAT_INCLUDE" "${DG_BISHENG_EXTRA_FLAGS:-}" "$TASK_QUEUE_ENABLE"'
    )
    res = _run(["bash", "-c", cmd])
    assert res.returncode == 0, res.stderr
    kv = dict(line.split("=", 1) for line in res.stdout.strip().splitlines())
    assert "e" not in kv["OPTS"], f"env_a5_jit.sh leaked set -e into caller shell: {kv['OPTS']}"
    assert kv["ACC"] == "ascend"
    assert kv["CORES"] == "28"
    assert kv["SHIM"].endswith("compat/bisheng_stl_pair_shim.h")
    assert "-DDEEP_GEMM_NUM_AI_CORES=28" in kv["EXTRA"]
    assert kv["TQ"] == "0"


def test_env_a5_jit_rejects_invalid_core_count() -> None:
    env = os.environ.copy()
    env["A5_AI_CORES"] = "30"
    res = _run(["bash", str(KIT_DIR / "env_a5_jit.sh"), "--print-exports"], env=env)
    assert res.returncode != 0
    assert "unsupported A5_AI_CORES" in res.stderr


# ---------------------------------------------------------------------------
# 5. 4 个补丁结构校验 + 真实 git apply / 幂等 / reverse / 冲突拦截
# ---------------------------------------------------------------------------


def _build_deepinfer_fixture(root: Path) -> Path:
    """构造与 DeepInfer@68f0edbe & DeepGEMM-Ascend@fd5d22d8 上下文一致的最小夹具仓。"""
    repo = root / "DeepInfer"
    (repo / "scripts").mkdir(parents=True)
    dg = repo / "vendor" / "DeepGEMM-Ascend"
    (dg / "csrc" / "jit").mkdir(parents=True)
    (dg / "csrc" / "jit_kernels").mkdir(parents=True)
    (dg / "deep_gemm" / "include" / "deep_gemm" / "layout").mkdir(parents=True)

    # scripts/build_shmem.sh (exact lines from DeepInfer@68f0edbe)
    (repo / "scripts" / "build_shmem.sh").write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            # Build the Ascend 950 SHMEM backend with the per-QP routing used by EPLB.
            set -euo pipefail

            wheel_dir=$(realpath -m "${1:?expected vendor wheel directory}")
            shmem_revision=5d034efc5ea4f7446324c54e0a19b07981121846
            json_revision=9cca280a4d0ccf0c08f47a99aa71d1b0e52f8d03  # nlohmann/json v3.11.3
            work_dir=$(mktemp -d)
            trap 'rm -rf -- "$work_dir"' EXIT

            checkout() {
              local dest=$1 url=$2 revision=$3
              git init -q "$dest"
              git -C "$dest" fetch -q --depth=1 --no-tags "$url" "$revision"
              git -C "$dest" checkout -q --detach "$revision"
            }

            checkout "$work_dir/shmem" https://github.com/hicann/shmem.git "$shmem_revision"
            checkout "$work_dir/shmem/3rdparty/json" https://github.com/nlohmann/json.git "$json_revision"

            mkdir -p "$wheel_dir"
            cd "$work_dir/shmem"
            VERSION="1.7.0+multilink.g${shmem_revision:0:8}" SOC_TYPE=Ascend950 ACLSHMEM_UDMA_SUPPORT=ON \\
              COMPILE_OPTIONS=-DACLSHMEM_MULTI_LINK_SUPPORT=ON \\
              python -m pip wheel --no-build-isolation --no-deps --wheel-dir "$work_dir/wheels" .
            python -m pip install --no-index --no-deps --force-reinstall "$work_dir"/wheels/cann_shmem-*.whl
            mv "$work_dir"/wheels/cann_shmem-*.whl "$wheel_dir/"
            """
        ),
        encoding="utf-8",
    )

    # scripts/build_vendor.sh (exact lines from DeepInfer@68f0edbe)
    (repo / "scripts" / "build_vendor.sh").write_text(
        textwrap.dedent(
            """\
            #!/bin/bash
            set -e

            REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
            VENDOR_DIR="${REPO_ROOT}/vendor"

            case "${DEEPINFER_ACCELERATOR:-nvidia}" in
              nvidia)
                BUILD_TARGET=CUDA
                PACKAGES=(DeepSelect FlashMLA DeepEP DeepGEMM)
                INSTALL=(deep_select flash_mla deep_ep deep_gemm)
                ;;
              ascend)
                BUILD_TARGET=ASCEND
                PACKAGES=(DeepSelect FlashMLA DeepEP-Ascend DeepGEMM-Ascend)
                INSTALL=(deep_select flash_mla deep_ep deep_gemm)
                ;;
              *)
                echo "Unsupported DEEPINFER_ACCELERATOR: '${DEEPINFER_ACCELERATOR}' (expect nvidia or ascend)" >&2
                exit 1
                ;;
            esac

            PLATFORM_TAG="${DEEPINFER_ACCELERATOR:-nvidia}-$(uname -m)"
            WHEEL_DIR="${WHEEL_DIR:-${REPO_ROOT}/build/${PLATFORM_TAG}/vendor-wheels}"

            echo "📥 Initializing submodules ..."
            git -C "${REPO_ROOT}" submodule update --init
            """
        ),
        encoding="utf-8",
    )

    # scripts/build.sh (exact lines from DeepInfer@68f0edbe)
    (repo / "scripts" / "build.sh").write_text(
        textwrap.dedent(
            """\
            #!/bin/bash
            # shellcheck disable=SC2329

            set -e

            set_max_jobs() {
              export MAX_JOBS="${MAX_JOBS:-16}"
              echo "Setting MAX_JOBS to $MAX_JOBS"
            }

            PY_BUILDTAG=$(python -c "import sys, sysconfig; print(f'{sysconfig.get_platform()}-{sys.implementation.cache_tag}')")
            PLATFORM_TAG="${DEEPINFER_ACCELERATOR:-nvidia}-$(uname -m)"
            BUILD_BASE="build/$PLATFORM_TAG"
            SO_DST="deepinfer/_so/$PLATFORM_TAG"

            _build() {
              set_max_jobs
              python setup.py build --build-base "$BUILD_BASE"
              (
                set +e
                set -x
                shopt -s failglob
                mkdir -p "$SO_DST"
                for so in "${BUILD_BASE}/lib.${PY_BUILDTAG}/deepinfer/"*.so; do
                  ln -fs "$(realpath --relative-to="$SO_DST" "$so")" "$SO_DST/"
                done
              )
              [ -n "$(ls -A "$SO_DST")" ] || { echo "No .so was linked into $SO_DST" >&2; exit 1; }
              python -m compileall deepinfer -j "$MAX_JOBS" -q
            }
            """
        ),
        encoding="utf-8",
    )

    # vendor/DeepGEMM-Ascend/csrc/jit/jit.hpp (exact hunks from fd5d22d8)
    (dg / "csrc" / "jit" / "jit.hpp").write_text(
        textwrap.dedent(
            """\
            #pragma once

            #include <array>
            #include <cstring>
            #include <filesystem>
            #include <memory>
            #include <string>
            #include <type_traits>

            inline void init_jit(const std::string& version, const std::string& library_root_path) {
                jit = deep_jit::LazyInit<AscendJIT>([config] {
                    auto jit_runtime = std::make_shared<AscendJIT>(config);
                    jit_runtime->default_compiler_options.extra_bisheng_flags.emplace_back(
                        "--cce-disable-vf-stack-reserved-ubuf");
                    jit_runtime->default_compiler_options.extra_bisheng_flags.emplace_back("-std=c++20");
                    if (deep_jit::get_env<bool>("DG_JIT_WITH_LINEINFO"))
                        jit_runtime->default_compiler_options.debug_info = true;
                    return jit_runtime;
                });
            }
            """
        ),
        encoding="utf-8",
    )

    # vendor/DeepGEMM-Ascend/deep_gemm/include/deep_gemm/common.hpp
    (dg / "deep_gemm" / "include" / "deep_gemm" / "common.hpp").write_text(
        textwrap.dedent(
            """\
            #pragma once
            template <typename T1, typename T2>
            __aicore__ constexpr auto aligned(T1 a, T2 b) -> decltype(a + b) { return (a + b - 1) / b * b; }

            // Ascend 950DT core topology
            inline constexpr uint32_t kNumAICores = 32;
            inline constexpr uint32_t kNumAIVs = 2 * kNumAICores;
            inline constexpr uint32_t kNumLocalityDomains = 2;
            inline constexpr uint32_t kNumAICoresPerDomain = kNumAICores / kNumLocalityDomains;
            """
        ),
        encoding="utf-8",
    )

    # vendor/DeepGEMM-Ascend/csrc/jit_kernels/mega_mhc.hpp
    (dg / "csrc" / "jit_kernels" / "mega_mhc.hpp").write_text(
        textwrap.dedent(
            """\
            static int get_epilogue_block_m(int64_t shape_m) {
                return shape_m <= 96 ? 8 : 16;
            }

            static uint32_t get_norm_block_h(int64_t shape_m, int64_t shape_h, int epilogue_block_m) {
                using namespace layout::mega_mhc;

                const auto num_mix_tasks = ceil_div(shape_m, epilogue_block_m);
                const auto num_norm_tasks = num_mix_tasks * (shape_h / 1024);
                // Use H1024 when Norm/Quant and Mix fit on separate AIVs
                if (num_norm_tasks + num_mix_tasks <= kNumAIVCores)
                    return 1024;
                return shape_h <= 8192 ? shape_h / 4 : (shape_h % 2048 == 0 ? 2048 : 1024);
            }

            // Use M16 only when it balances AIC work and Norm/Quant fits one wave
            static uint32_t get_main_block_m(int64_t shape_m, int64_t shape_h, int epilogue_block_m, uint32_t norm_block_h) {
                using namespace layout::mega_mhc;

                const auto num_epilogue_tasks = ((shape_m + epilogue_block_m - 1) / epilogue_block_m) * (shape_h / norm_block_h);
                // Keep M32 when Norm/Quant needs more than one AIV wave
                if (num_epilogue_tasks > kNumAIVCores)
                    return BLOCK_M;

                // Count valid rows on the busiest AIC, including the partial final block
                const auto max_rows_per_aic = [&](int64_t block_m) {
                    const auto rows_per_chunk = kNumAICoresPerSplit * block_m;
                    return shape_m / rows_per_chunk * block_m + std::min(shape_m % rows_per_chunk, block_m);
                };
                return max_rows_per_aic(BLOCK_M) - max_rows_per_aic(BLOCK_M / 2) >= BLOCK_M / 2 ? BLOCK_M / 2 : BLOCK_M;
            }

            static void launch_mega_mhc() {
                const bool is_sf_row_major = y_sf.has_value() && y_sf->stride(1) == 1;
                const c10::OptionalDeviceGuard device_guard(x.is_meta() ? std::nullopt : std::make_optional(x.device()));
                const uint32_t num_ai_cores = runtime->get_num_sms();
                DJ_HOST_ASSERT(num_ai_cores == kNumAICores);
                const int epilogue_block_m = get_epilogue_block_m(shape_m);
                const uint32_t norm_block_h = get_norm_block_h(shape_m, shape_h, epilogue_block_m);
                // Assign Mix from the last AIV if its M blocks and the Norm/Quant H tiles fit on separate cores
                const auto tasks_per_m_block = 1 + shape_h / norm_block_h;
                const bool mix_on_tail_aivs = shape_m <= epilogue_block_m * (kNumAIVCores / tasks_per_m_block);
                const uint32_t block_m = get_main_block_m(shape_m, shape_h, epilogue_block_m, norm_block_h);
                // Keep one coefficient block per resident M block on the busiest AIC
                const uint32_t num_l1_coeff_stages = ceil_div(std::min<int64_t>(shape_m, kNumTokensPerChunk), kNumAICoresPerSplit * block_m);
                DJ_HOST_ASSERT(not mix_on_tail_aivs or shape_m <= kNumTokensPerChunk);
                // Keep early BF16/SF stores independent of the RMS workspace layout
                const bool split_norm_quant = y_bf16.has_value() and y_fp8.has_value() and mix_on_tail_aivs;
                const bool full_m_blocks = shape_m % block_m == 0;
                const auto code = std::format(R"(
            #include <deep_gemm/mega_mhc.hpp>

            static void __instantiate() {{
                auto p = reinterpret_cast<void*>(&deep_gemm::mega_mhc::mega_mhc_kernel<
                    {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}>);
            }}
            )", shape_h * kNumRoutes, norm_block_h, num_l1_coeff_stages,
                    is_sf_row_major, y_bf16.has_value(), y_fp8.has_value(), epilogue_block_m, mix_on_tail_aivs, block_m, split_norm_quant, full_m_blocks);
                if (runtime->get_dry_run()) {
                    jit->compile_without_load("mega_mhc", code, {.optimize_level = "3"});
                    return;
                }
                const auto kernel = jit->compile("mega_mhc", code, {.optimize_level = "3"});

                const MegaHCWorkspaceLayout<kNumHCOutputs, kNumKSplits> workspace_layout(shape_m);
                // Shifted needs intermediate BF16 Y even when only FP8 is requested
                const uint64_t num_y_bytes = !y_bf16.has_value() ? uint64_t(shape_m) * shape_h * sizeof(uint16_t) : 0;
                const auto workspace = torch::empty({static_cast<int64_t>(workspace_layout.num_bytes + num_y_bytes)}, x.options().dtype(torch::kByte));
            }
            """
        ),
        encoding="utf-8",
    )

    # vendor/DeepGEMM-Ascend/deep_gemm/include/deep_gemm/layout/mega_mhc.hpp
    (dg / "deep_gemm" / "include" / "deep_gemm" / "layout" / "mega_mhc.hpp").write_text(
        textwrap.dedent(
            """\
            constexpr uint32_t BLOCK_K = 512;
            constexpr uint32_t MAD_K = 64;
            constexpr uint32_t SUB_BLOCK_M = BLOCK_M / kNumSubAIVs;
            constexpr uint32_t BLOCK_H = BLOCK_K / kNumRoutes;
            constexpr uint32_t kNumKSplits = 8;

            // Split-K partitions
            static_assert(kNumKSplits > 0 && kNumAICores >= kNumKSplits && kNumAICores % kNumKSplits == 0);
            constexpr uint32_t kNumAIVCores = kNumAICores * kNumSubAIVs;
            constexpr uint32_t kNumAICoresPerSplit = kNumAICores / kNumKSplits;

            // Fixed Prenorm L0C residency budget per AIC, independent of the M block size
            constexpr uint32_t kNumPrenormL0CBytes = 32 * 1024;
            constexpr uint32_t kNumTokensPerChunk = kNumPrenormL0CBytes / (BLOCK_N * sizeof(float)) * kNumAICoresPerSplit;

            // Host/device argument packs for the Mix and Norm/Quant consumers
            struct MixArgs {
                gm_ptr<float> scales;
            };

            // Prenorm [ceil(M/64), splits, 64, N], then HC [ceil(M/64), splits, 64]
            // RMS reserves the same capacity as HC, packed into smaller M groups by the kernel
            template <uint32_t SHAPE_N, uint32_t kNumKSplits>
            struct MegaHCWorkspaceLayout {
                const uint64_t num_rows;
                const WorkspaceBuffer prenorm{0, num_rows * SHAPE_N};
                const WorkspaceBuffer hc_sqr_sum{prenorm.offset + prenorm.num_elements, num_rows};
                const WorkspaceBuffer rms_sqr_sum{hc_sqr_sum.offset + hc_sqr_sum.num_elements, num_rows};
                const uint64_t num_bytes = (rms_sqr_sum.offset + rms_sqr_sum.num_elements) * sizeof(float);

                constexpr __aicore__ explicit MegaHCWorkspaceLayout(uint32_t shape_m)
                    : num_rows(((uint64_t(shape_m) + kWorkspaceBlockM - 1) / kWorkspaceBlockM) * kNumKSplits * kWorkspaceBlockM) {}
            };

            } // namespace deep_gemm::layout::mega_mhc
            """
        ),
        encoding="utf-8",
    )

    # vendor/DeepGEMM-Ascend/deep_gemm/include/deep_gemm/mega_mhc.hpp
    (dg / "deep_gemm" / "include" / "deep_gemm" / "mega_mhc.hpp").write_text(
        textwrap.dedent(
            """\
            namespace deep_gemm::mega_mhc {

            using namespace layout::mega_mhc;

            template <
                uint32_t SHAPE_K, uint32_t NORM_BLOCK_H, uint32_t kNumL1CoeffStages,
                bool kIsSFRowMajor = false, bool kStoreBF16 = true, bool kStoreFP8 = true,
                uint32_t kEpilogueBlockM = 16, bool kMixOnTailAIVs = false,
                uint32_t BLOCK_M = layout::mega_mhc::BLOCK_M, bool kSplitNormQuant = false, bool kFullMBlocks = false
            >
            __global__ __mix__(1, 2) void mega_mhc_kernel(KernelArgs) {
                static_assert(BLOCK_M == 16 or BLOCK_M == 32);
                static_assert(kEpilogueBlockM == 8 or kEpilogueBlockM == 16);
                constexpr uint32_t SUB_BLOCK_M = BLOCK_M / kNumSubAIVs;
                constexpr uint32_t kFFTSChunkFlagOffset = 0;

                // Workspace for Prenorm partials and HC/RMS square sums
                const MegaHCWorkspaceLayout<kNumHCOutputs, kNumKSplits> workspace_layout(shape_m);
                const gm_ptr<float> gm_prenorm(kNumHCOutputs, reinterpret_cast<uintptr_t>(workspace_layout.prenorm.get_ptr(workspace)));
                const gm_ptr<float> gm_sqr_sum(1, reinterpret_cast<uintptr_t>(workspace_layout.hc_sqr_sum.get_ptr(workspace)));
                const gm_ptr<float> gm_rms_sqr_sum(1, reinterpret_cast<uintptr_t>(workspace_layout.rms_sqr_sum.get_ptr(workspace)));

                    constexpr uint32_t kNumMainStepsBeforeNorm = 4;
                    constexpr uint32_t kSqrSumMStride = kNumAICoresPerSplit * BLOCK_M;
                    constexpr uint32_t kSqrSumGMStride = get_sqr_sum_m_stride_bytes<kNumKSplits, kSqrSumMStride>();

                    // RMS groups contain whole producer stores and whole epilogue tasks
                    constexpr uint32_t kRMSSqrSumBlockM = kEpilogueBlockM > SUB_BLOCK_M ? kEpilogueBlockM : SUB_BLOCK_M;

                        if (num_sqr_sum_m_blocks > 0) {
                            asc_unlock(PIPE_V, kUBSqrSumBufOffset);
                            asc_lock(PIPE_MTE3, kUBSqrSumBufOffset);
                            const uint64_t workspace_m_idx = get_workspace_m_idx<kNumKSplits, SUB_BLOCK_M>(sub_m_idx, k_split_idx);
                            asc_copy_ub2gm_align(gm_sqr_sum.index(workspace_m_idx, 0).ptr(), ub_hc_sqr_sum.ptr(), num_sqr_sum_m_blocks,
                                                 SUB_BLOCK_M * sizeof(float), asc_store_l2_cache_mode::NORMAL_FIRST_VICTIM,
                                                 kSqrSumGMStride, ub_hc_sqr_sum.size_per_stage());
                            const uint64_t rms_workspace_m_idx =
                                sub_m_idx / kRMSSqrSumBlockM * kRMSSqrSumBlockM * kNumKSplits + k_split_idx * kRMSSqrSumBlockM + sub_m_idx % kRMSSqrSumBlockM;
                            asc_copy_ub2gm_align(gm_rms_sqr_sum.index(rms_workspace_m_idx, 0).ptr(), ub_rms_sqr_sum.ptr(), num_sqr_sum_m_blocks,
                                                 SUB_BLOCK_M * sizeof(float), asc_store_l2_cache_mode::NORMAL_FIRST_VICTIM,
                                                 kSqrSumGMStride, ub_rms_sqr_sum.size_per_stage());
                        }

                        // Norm needs only AIV Y/statistics; final Prenorm FIX can overlap its drain
            }
            """
        ),
        encoding="utf-8",
    )

    for target in (repo, dg):
        assert _run(["git", "init", "-q"], cwd=target).returncode == 0
    return repo


def test_patch_files_have_valid_unified_diff_headers() -> None:
    for patch in PATCH_FILES:
        text = patch.read_text(encoding="utf-8")
        assert "\ndiff --git " in text or text.startswith("diff --git "), f"{patch.name} missing diff header"
        assert "\n@@ " in text, f"{patch.name} missing hunk header"


def test_apply_patches_lifecycle_28core_and_32core(tmp_path: Path) -> None:
    repo = _build_deepinfer_fixture(tmp_path)
    apply_sh = str(KIT_DIR / "apply_patches.sh")

    # 32-core default: patch 03 is skipped, patches 01/02/04 check cleanly
    r_chk32 = _run(["bash", apply_sh, "--repo", str(repo), "--check", "--ai-cores", "32"])
    assert r_chk32.returncode == 0, r_chk32.stdout + r_chk32.stderr
    assert "[SKIP]    03-ai-cores" in r_chk32.stdout
    assert "[OK]      01-bisheng-jit -> READY" in r_chk32.stdout
    assert "[OK]      02-shmem-lld -> READY" in r_chk32.stdout
    assert "[OK]      04-build-strict -> READY" in r_chk32.stdout

    # 28-core: all 4 patches apply cleanly + write manifest
    r_app28 = _run(["bash", apply_sh, "--repo", str(repo), "--apply", "--ai-cores", "28"])
    assert r_app28.returncode == 0, r_app28.stdout + r_app28.stderr
    manifest = repo / ".lake-a5-patches.manifest"
    assert manifest.is_file()
    manifest_text = manifest.read_text(encoding="utf-8")
    assert "a5_ai_cores=28" in manifest_text
    for pid in ("01-bisheng-jit", "02-shmem-lld", "03-ai-cores", "04-build-strict"):
        assert f"patch={pid} " in manifest_text

    # 幂等：二次 --apply 识别 ALREADY_APPLIED 且不报错
    r_idem = _run(["bash", apply_sh, "--repo", str(repo), "--apply", "--ai-cores", "28"])
    assert r_idem.returncode == 0, r_idem.stdout + r_idem.stderr
    assert "ALREADY_APPLIED" in r_idem.stdout

    # 校验关键补丁内容已写入
    assert "DG_BISHENG_GCC_TOOLCHAIN" in (repo / "vendor/DeepGEMM-Ascend/csrc/jit/jit.hpp").read_text(encoding="utf-8")
    assert "-Wl,--allow-shlib-undefined" in (repo / "scripts/build_shmem.sh").read_text(encoding="utf-8")
    assert "DEEP_GEMM_NUM_AI_CORES" in (repo / "vendor/DeepGEMM-Ascend/deep_gemm/include/deep_gemm/common.hpp").read_text(encoding="utf-8")
    assert "set +e" not in (repo / "scripts/build.sh").read_text(encoding="utf-8")
    assert 'WHEEL_DIR="${PWD}/${WHEEL_DIR}"' in (repo / "scripts/build_vendor.sh").read_text(encoding="utf-8")

    # --reverse 完整回滚并清理 manifest
    r_rev = _run(["bash", apply_sh, "--repo", str(repo), "--reverse", "--ai-cores", "28"])
    assert r_rev.returncode == 0, r_rev.stdout + r_rev.stderr
    assert not manifest.exists()
    assert "set +e" in (repo / "scripts/build.sh").read_text(encoding="utf-8")


def test_apply_patches_aborts_atomically_on_conflict(tmp_path: Path) -> None:
    repo = _build_deepinfer_fixture(tmp_path)
    # 破坏 scripts/build.sh 制造冲突，验证不会半途改动其他文件（如 build_shmem.sh）
    (repo / "scripts" / "build.sh").write_text("#!/bin/bash\n# diverged upstream\n", encoding="utf-8")
    orig_shmem = (repo / "scripts" / "build_shmem.sh").read_text(encoding="utf-8")

    res = _run(["bash", str(KIT_DIR / "apply_patches.sh"), "--repo", str(repo), "--apply"])
    assert res.returncode != 0
    assert "CONFLICT" in res.stderr
    assert (repo / "scripts" / "build_shmem.sh").read_text(encoding="utf-8") == orig_shmem
    assert not (repo / ".lake-a5-patches.manifest").exists()


def test_patched_build_sh_does_not_swallow_link_failure(tmp_path: Path) -> None:
    """验证打完 04 号补丁的 scripts/build.sh 在 ln 失败时立刻报错退出，不再吞错。"""
    repo = _build_deepinfer_fixture(tmp_path)
    r_app = _run(
        [
            "bash",
            str(KIT_DIR / "apply_patches.sh"),
            "--repo",
            str(repo),
            "--apply",
            "--disable-bisheng-jit-patch",
            "--disable-shmem-lld-patch",
        ]
    )
    assert r_app.returncode == 0, r_app.stderr

    # 补全 CLI 入口并构造阻断 symlink 的目录冲突（对齐上游 PR #323 回归场景）
    build_sh = repo / "scripts" / "build.sh"
    build_sh.write_text(
        build_sh.read_text(encoding="utf-8") + '\ncase "$1" in build) _build ;; esac\n',
        encoding="utf-8",
    )
    src_dir = repo / "build" / "ascend-fixture" / "lib.fixture" / "deepinfer"
    src_dir.mkdir(parents=True)
    (src_dir / "a.so").write_text("fresh", encoding="utf-8")
    dst_dir = repo / "deepinfer" / "_so" / "ascend-fixture"
    (dst_dir / "a.so").mkdir(parents=True)  # 同名目录阻塞 ln -fs

    wrapper = textwrap.dedent(
        """\
        python() {
          case "$*" in
            -c*) printf 'fixture\\n' ;;
            "setup.py build "*) return 0 ;;
            "-m compileall "*) printf 'COMPILEALL_REACHED\\n' ;;
            *) return 1 ;;
          esac
        }
        uname() { printf 'fixture\\n'; }
        export -f python uname
        exec bash "$1" build
        """
    )
    env = os.environ.copy()
    env.update(DEEPINFER_ACCELERATOR="ascend", LC_ALL="C")
    res = _run(["bash", "-c", wrapper, "test", str(build_sh)], cwd=repo, env=env)
    assert res.returncode != 0
    assert "COMPILEALL_REACHED" not in res.stdout


# ---------------------------------------------------------------------------
# 6. build_deepinfer_a5.sh --dry-run 与参数校验
# ---------------------------------------------------------------------------


def test_build_deepinfer_a5_dry_run_32core_and_28core(tmp_path: Path) -> None:
    build_sh = str(KIT_DIR / "build_deepinfer_a5.sh")
    env = os.environ.copy()
    env["DG_BISHENG_GCC_TOOLCHAIN"] = "/usr"

    # 默认 32 核 + 相对 wheel-dir 必须被规范为绝对路径
    r32 = _run(
        [
            "bash",
            build_sh,
            "--dry-run",
            "--repo",
            "rel-deepinfer",
            "--wheel-dir",
            "rel-wheels",
            "--venv",
            str(tmp_path / "venv"),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r32.returncode == 0, r32.stdout + r32.stderr
    assert f"wheel_dir:         {tmp_path / 'rel-wheels'} (absolute)" in r32.stdout
    assert "ai_cores:          32" in r32.stdout
    assert "ai_cores=0" in r32.stdout
    assert "dry-run complete" in r32.stdout

    # 28 核模式自动开启 03 补丁与 -DDEEP_GEMM_NUM_AI_CORES=28
    r28 = _run(
        [
            "bash",
            build_sh,
            "--dry-run",
            "--ai-cores",
            "28",
            "--repo",
            str(tmp_path / "DeepInfer"),
            "--venv",
            str(tmp_path / "venv"),
        ],
        cwd=tmp_path,
        env=env,
    )
    assert r28.returncode == 0, r28.stdout + r28.stderr
    assert "ai_cores:          28" in r28.stdout
    assert "ai_cores=1" in r28.stdout
    assert "--enable-core-patch" in r28.stdout
    assert "LAKE_BISHENG_INJECT_AI_CORES=1" in r28.stdout


def test_build_deepinfer_a5_rejects_invalid_args() -> None:
    r = _run(["bash", str(KIT_DIR / "build_deepinfer_a5.sh"), "--dry-run", "--ai-cores", "24"])
    assert r.returncode != 0
    assert "unsupported --ai-cores" in r.stderr


# ---------------------------------------------------------------------------
# 7. preflight_check.sh --mock 全通过与逐项门禁失败
# ---------------------------------------------------------------------------


def test_preflight_mock_all_pass_and_json() -> None:
    pf = str(KIT_DIR / "preflight_check.sh")
    r_txt = _run(["bash", pf, "--mock"])
    assert r_txt.returncode == 0, r_txt.stdout + r_txt.stderr
    assert "fail=0" in r_txt.stdout

    r_json = _run(["bash", pf, "--mock", "--json"])
    assert r_json.returncode == 0, r_json.stdout + r_json.stderr
    data = json.loads(r_json.stdout)
    assert data["mock"] is True
    assert data["ok"] is True
    assert data["summary"]["fail"] == 0
    names = {c["name"] for c in data["checks"]}
    assert {"arch", "cann", "gcc", "python", "triton", "mooncake-npu", "memory_gib", "disk_free_gib"} <= names


@pytest.mark.parametrize(
    ("override", "expected_failed_check"),
    [
        ({"MOCK_ARCH": "x86_64"}, "arch"),
        ({"MOCK_CANN_VERSION": "9.2.0"}, "cann"),
        ({"MOCK_GCC_VERSION": "11.4.0"}, "gcc"),
        ({"MOCK_PYTHON_VERSION": "3.10.12"}, "python"),
        ({"MOCK_TRITON_VERSION": "missing"}, "triton"),
        ({"MOCK_MOONCAKE_VERSION": "0.3.13"}, "mooncake-npu"),
        ({"MOCK_MEM_GIB": "16"}, "memory_gib"),
        ({"MOCK_DISK_GIB": "20"}, "disk_free_gib"),
    ],
)
def test_preflight_mock_each_gate_fails_loudly(
    override: dict[str, str], expected_failed_check: str
) -> None:
    env = os.environ.copy()
    env.update(override)
    res = _run(["bash", str(KIT_DIR / "preflight_check.sh"), "--mock", "--json"], env=env)
    assert res.returncode != 0, f"expected failure for {override}, got:\n{res.stdout}"
    data = json.loads(res.stdout)
    assert data["ok"] is False
    failed = [c["name"] for c in data["checks"] if c["status"] == "FAIL"]
    assert expected_failed_check in failed, f"expected {expected_failed_check} in {failed}"
