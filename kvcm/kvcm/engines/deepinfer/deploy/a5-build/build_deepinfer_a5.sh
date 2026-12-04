#!/usr/bin/env bash
# Reproducible Ascend A5 (950DT, CANN 9.3) source build orchestrator for
# deepseek-ai/DeepInfer inside a clean, isolated Python 3.12 virtual environment.
#
# Key guarantees:
#   - Supports `--dry-run` to inspect the full build plan without modifying the
#     machine or requiring NPU hardware / network access.
#   - Normalizes WHEEL_DIR to an absolute path before invoking vendor builds
#     (prevents relative WHEEL_DIR breakage from DeepInfer PR #322).
#   - Uses `set -euo pipefail` everywhere and never swallows compile/link/pip
#     errors (prevents `set +e` masking from DeepInfer PR #323).
#   - Installs a toggleable bisheng wrapper + shim.h and applies auditable
#     patches via apply_patches.sh.
#   - Verifies all built extension modules via explicit `python -c "import ..."`.
set -euo pipefail

KIT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

DRY_RUN=0
REPO_DIR="${DEEPINFER_ROOT:-$PWD/DeepInfer}"
DEEPINFER_REPO_URL="${DEEPINFER_REPO_URL:-https://github.com/deepseek-ai/DeepInfer.git}"
DEEPINFER_REF="${DEEPINFER_REF:-68f0edbe7f273b2465303b014a5b763b0d3643df}"
VENV_DIR="${DEEPINFER_VENV:-/opt/deepinfer-venv}"
WHEEL_DIR="${WHEEL_DIR:-}"
LOG_DIR="${LOG_DIR:-$PWD/logs/a5-build}"
PYTHON_BASE="${PYTHON_BASE:-python3.12}"
A5_AI_CORES="${A5_AI_CORES:-32}"
MAX_JOBS="${MAX_JOBS:-16}"
GCC_TOOLCHAIN="${DG_BISHENG_GCC_TOOLCHAIN:-}"
MOONCAKE_NPU_VERSION="${MOONCAKE_NPU_VERSION:-0.3.14.post1}"
ASCEND_PIP_EXTRA_INDEX_URL="${ASCEND_PIP_EXTRA_INDEX_URL:-https://repo.huaweicloud.com/ascend/repos/pypi https://repo.huaweicloud.com/ascend/repos/pypi/nightly}"
INSTALL_MOONCAKE="${INSTALL_MOONCAKE:-1}"

SKIP_PREFLIGHT=0
SKIP_CLONE=0
SKIP_VENV_CREATE=0
SKIP_PATCHES=0
SKIP_VERIFY=0
CLEAN_VENV=0

ENABLE_BISHENG_WRAPPER="${ENABLE_BISHENG_WRAPPER:-1}"
PATCH_BISHENG_JIT="${PATCH_BISHENG_JIT:-1}"
PATCH_SHMEM_LLD="${PATCH_SHMEM_LLD:-1}"
PATCH_CORE_COUNT="${PATCH_CORE_COUNT:-auto}"
PATCH_BUILD_STRICT="${PATCH_BUILD_STRICT:-1}"

usage() {
  cat <<'EOF'
Usage: build_deepinfer_a5.sh [options]

Options:
  --dry-run                    Print full build plan and resolved env/commands without executing
  --repo <dir>                 DeepInfer source directory (default: $PWD/DeepInfer)
  --repo-url <url>             DeepInfer git URL (default: https://github.com/deepseek-ai/DeepInfer.git)
  --ref <sha>                  Pinned DeepInfer commit/ref (default: 68f0edbe7f273b2465303b014a5b763b0d3643df)
  --venv <dir>                 Clean Python 3.12 venv directory (default: /opt/deepinfer-venv)
  --clean-venv                 Recreate venv from scratch (--clear)
  --python <bin>               Base Python 3.12 binary to create venv (default: python3.12)
  --wheel-dir <dir>            Vendor wheel output dir (always normalized to absolute path)
  --log-dir <dir>              Directory for timestamped build logs (default: $PWD/logs/a5-build)
  --ai-cores <28|32>           Ascend 950DT AI core count (default: 32; 28 enables 28-core patch)
  --max-jobs <N>               Parallel compilation jobs (default: 16)
  --gcc-toolchain <dir>        Explicit GCC >= 13 toolchain prefix for bisheng
  --mooncake-version <ver>     Pinned mooncake-transfer-engine-npu version (default: 0.3.14.post1)
  --skip-mooncake              Do not install mooncake-transfer-engine-npu
  --skip-preflight             Skip preflight_check.sh
  --skip-clone                 Use existing --repo without git clone/checkout
  --skip-venv-create           Reuse existing --venv without running `python -m venv`
  --skip-patches               Do not run apply_patches.sh
  --skip-verify                Skip post-build Python import verification
  --disable-bisheng-wrapper    Do not prepend compat/bisheng-wrapper.sh to PATH
  --disable-bisheng-jit-patch  Disable 01-deepgemm-bisheng-jit-env.patch
  --disable-shmem-lld-patch    Disable 02-shmem-lld-glibc-private.patch
  --enable-core-patch          Force-enable 03-deepgemm-950dt-ai-cores.patch
  --disable-core-patch         Force-disable 03-deepgemm-950dt-ai-cores.patch
  --disable-build-strict-patch Disable 04-build-scripts-strict-wheel-dir.patch
  -h, --help                   Show this help
EOF
}

require_val() {
  if [[ "$1" -lt 2 ]]; then
    echo "[build_deepinfer_a5] ERROR: $2 requires a value" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --repo) require_val $# "$1"; REPO_DIR="$2"; shift 2 ;;
    --repo-url) require_val $# "$1"; DEEPINFER_REPO_URL="$2"; shift 2 ;;
    --ref) require_val $# "$1"; DEEPINFER_REF="$2"; shift 2 ;;
    --venv) require_val $# "$1"; VENV_DIR="$2"; shift 2 ;;
    --clean-venv) CLEAN_VENV=1; shift ;;
    --python) require_val $# "$1"; PYTHON_BASE="$2"; shift 2 ;;
    --wheel-dir) require_val $# "$1"; WHEEL_DIR="$2"; shift 2 ;;
    --log-dir) require_val $# "$1"; LOG_DIR="$2"; shift 2 ;;
    --ai-cores) require_val $# "$1"; A5_AI_CORES="$2"; shift 2 ;;
    --max-jobs) require_val $# "$1"; MAX_JOBS="$2"; shift 2 ;;
    --gcc-toolchain) require_val $# "$1"; GCC_TOOLCHAIN="$2"; shift 2 ;;
    --mooncake-version) require_val $# "$1"; MOONCAKE_NPU_VERSION="$2"; shift 2 ;;
    --skip-mooncake) INSTALL_MOONCAKE=0; shift ;;
    --skip-preflight) SKIP_PREFLIGHT=1; shift ;;
    --skip-clone) SKIP_CLONE=1; shift ;;
    --skip-venv-create) SKIP_VENV_CREATE=1; shift ;;
    --skip-patches) SKIP_PATCHES=1; shift ;;
    --skip-verify) SKIP_VERIFY=1; shift ;;
    --disable-bisheng-wrapper) ENABLE_BISHENG_WRAPPER=0; shift ;;
    --disable-bisheng-jit-patch) PATCH_BISHENG_JIT=0; shift ;;
    --disable-shmem-lld-patch) PATCH_SHMEM_LLD=0; shift ;;
    --enable-core-patch) PATCH_CORE_COUNT=1; shift ;;
    --disable-core-patch) PATCH_CORE_COUNT=0; shift ;;
    --disable-build-strict-patch) PATCH_BUILD_STRICT=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "[build_deepinfer_a5] ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${A5_AI_CORES}" in
  28|32) ;;
  *)
    echo "[build_deepinfer_a5] ERROR: unsupported --ai-cores='${A5_AI_CORES}' (expected 28 or 32)" >&2
    exit 2
    ;;
esac

if ! [[ "${MAX_JOBS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "[build_deepinfer_a5] ERROR: --max-jobs must be a positive integer, got '${MAX_JOBS}'" >&2
  exit 2
fi

abs_path() {
  local raw="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath -m "${raw}"
  else
    case "${raw}" in
      /*) printf '%s\n' "${raw}" ;;
      *) printf '%s/%s\n' "${PWD}" "${raw}" ;;
    esac
  fi
}

REPO_DIR=$(abs_path "${REPO_DIR}")
VENV_DIR=$(abs_path "${VENV_DIR}")
LOG_DIR=$(abs_path "${LOG_DIR}")
if [[ -z "${WHEEL_DIR}" ]]; then
  WHEEL_DIR="${REPO_DIR}/build/ascend-aarch64/vendor-wheels"
fi
WHEEL_DIR=$(abs_path "${WHEEL_DIR}")

if [[ "${PATCH_CORE_COUNT}" == "auto" ]]; then
  if [[ "${A5_AI_CORES}" == "28" ]]; then
    PATCH_CORE_COUNT=1
  else
    PATCH_CORE_COUNT=0
  fi
fi

# Prepare apply_patches.sh CLI args
PATCH_ARGS=(--repo "${REPO_DIR}" --ai-cores "${A5_AI_CORES}")
[[ "${PATCH_BISHENG_JIT}" == "1" ]] && PATCH_ARGS+=(--enable-bisheng-jit-patch) || PATCH_ARGS+=(--disable-bisheng-jit-patch)
[[ "${PATCH_SHMEM_LLD}" == "1" ]] && PATCH_ARGS+=(--enable-shmem-lld-patch) || PATCH_ARGS+=(--disable-shmem-lld-patch)
[[ "${PATCH_CORE_COUNT}" == "1" ]] && PATCH_ARGS+=(--enable-core-patch) || PATCH_ARGS+=(--disable-core-patch)
[[ "${PATCH_BUILD_STRICT}" == "1" ]] && PATCH_ARGS+=(--enable-build-strict-patch) || PATCH_ARGS+=(--disable-build-strict-patch)

TIMESTAMP=$(date -u +%Y%m%dT%H%M%SZ)
BUILD_LOG="${LOG_DIR}/deepinfer-a5-${TIMESTAMP}.log"

step() {
  echo
  echo "==== $* ===="
}

run_cmd() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    printf '[exec]'
    printf ' %q' "$@"
    printf '\n'
    "$@"
  fi
}

step "0. Ascend A5 Build Plan"
cat <<EOF
  mode:              $( [[ "${DRY_RUN}" -eq 1 ]] && echo "DRY-RUN" || echo "EXECUTE" )
  kit_dir:           ${KIT_DIR}
  repo_dir:          ${REPO_DIR}
  repo_url:          ${DEEPINFER_REPO_URL}
  pinned_ref:        ${DEEPINFER_REF}
  venv_dir:          ${VENV_DIR} (clean=${CLEAN_VENV}, python=${PYTHON_BASE})
  wheel_dir:         ${WHEEL_DIR} (absolute)
  log_file:          ${BUILD_LOG}
  ai_cores:          ${A5_AI_CORES}
  max_jobs:          ${MAX_JOBS}
  gcc_toolchain:     ${GCC_TOOLCHAIN:-<auto-detect>}
  bisheng_wrapper:   ${ENABLE_BISHENG_WRAPPER}
  patches:           bisheng_jit=${PATCH_BISHENG_JIT} shmem_lld=${PATCH_SHMEM_LLD} ai_cores=${PATCH_CORE_COUNT} build_strict=${PATCH_BUILD_STRICT}
  mooncake_npu:      $( [[ "${INSTALL_MOONCAKE}" -eq 1 ]] && echo "${MOONCAKE_NPU_VERSION}" || echo "disabled" )
EOF

if [[ "${A5_AI_CORES}" == "28" ]]; then
  echo "  [NOTE] 28-core Ascend 950DT selected: DeepGEMM-Ascend CoreGeometry patch enabled and -DDEEP_GEMM_NUM_AI_CORES=28 exported."
  echo "  [NOTE] Verify FlashMLA/MegaMoE runtime behavior on 28-core hardware (see README.md §28-core notes)."
fi

step "1. Preflight Check"
if [[ "${SKIP_PREFLIGHT}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] preflight skipped (--skip-preflight)"
else
  run_cmd bash "${KIT_DIR}/preflight_check.sh" --pre-venv --python "${PYTHON_BASE}" --check-dir "$(dirname "${REPO_DIR}")"
fi

step "2. Create Clean Python 3.12 Virtual Environment"
if [[ "${SKIP_VENV_CREATE}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] venv creation skipped (--skip-venv-create)"
else
  venv_flags=()
  [[ "${CLEAN_VENV}" -eq 1 ]] && venv_flags+=(--clear)
  # Intentionally omit --system-site-packages to isolate from vllm-ascend's torch/triton.
  run_cmd "${PYTHON_BASE}" -m venv "${venv_flags[@]}" "${VENV_DIR}"
fi
VENV_PYTHON="${VENV_DIR}/bin/python"
VENV_PIP="${VENV_DIR}/bin/pip"

step "3. Checkout DeepInfer Source @ ${DEEPINFER_REF}"
if [[ "${SKIP_CLONE}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] clone/checkout skipped (--skip-clone)"
else
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    run_cmd git clone --recursive "${DEEPINFER_REPO_URL}" "${REPO_DIR}"
    run_cmd git -C "${REPO_DIR}" checkout "${DEEPINFER_REF}"
    run_cmd git -C "${REPO_DIR}" submodule update --init --recursive
  else
    if [[ ! -d "${REPO_DIR}/.git" ]]; then
      git clone --recursive "${DEEPINFER_REPO_URL}" "${REPO_DIR}"
    else
      git -C "${REPO_DIR}" fetch --tags origin
    fi
    git -C "${REPO_DIR}" checkout "${DEEPINFER_REF}"
    git -C "${REPO_DIR}" submodule update --init --recursive
  fi
fi

step "4. Apply Auditable A5 Patches"
if [[ "${SKIP_PATCHES}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] patches skipped (--skip-patches)"
else
  run_cmd bash "${KIT_DIR}/apply_patches.sh" --apply "${PATCH_ARGS[@]}"
fi

step "5. Configure Bisheng Compat Wrapper & A5 JIT Env"
export A5_AI_CORES
[[ -n "${GCC_TOOLCHAIN}" ]] && export DG_BISHENG_GCC_TOOLCHAIN="${GCC_TOOLCHAIN}"
# shellcheck source=env_a5_jit.sh
source "${KIT_DIR}/env_a5_jit.sh"

WRAPPER_BIN_DIR=""
cleanup_wrapper() {
  if [[ -n "${WRAPPER_BIN_DIR}" && -d "${WRAPPER_BIN_DIR}" ]]; then
    rm -rf "${WRAPPER_BIN_DIR}"
  fi
}
trap cleanup_wrapper EXIT

if [[ "${ENABLE_BISHENG_WRAPPER}" == "1" ]]; then
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] install symlink <tmp>/bisheng -> ${KIT_DIR}/compat/bisheng-wrapper.sh and prepend to PATH"
    echo "[dry-run] export LAKE_BISHENG_SHIM_H=${DG_BISHENG_COMPAT_INCLUDE}"
    [[ -n "${DG_BISHENG_GCC_TOOLCHAIN:-}" ]] && echo "[dry-run] export LAKE_BISHENG_GCC_TOOLCHAIN=${DG_BISHENG_GCC_TOOLCHAIN}"
    [[ "${A5_AI_CORES}" == "28" ]] && echo "[dry-run] export LAKE_BISHENG_INJECT_AI_CORES=1"
  else
    WRAPPER_BIN_DIR=$(mktemp -d -t lake-bisheng-wrap.XXXXXX)
    ln -sf "${KIT_DIR}/compat/bisheng-wrapper.sh" "${WRAPPER_BIN_DIR}/bisheng"
    export PATH="${WRAPPER_BIN_DIR}:${VENV_DIR}/bin:${PATH}"
    export LAKE_BISHENG_ALLOW_SHLIB_UNDEFINED=1
    if [[ "${A5_AI_CORES}" == "28" ]]; then
      export LAKE_BISHENG_INJECT_AI_CORES=1
    fi
  fi
else
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    export PATH="${VENV_DIR}/bin:${PATH}"
  fi
fi

step "6. Install DeepInfer Ascend Requirements & Mooncake NPU"
run_cmd "${VENV_PYTHON}" -m pip install --upgrade pip setuptools wheel
run_cmd "${VENV_PIP}" install -r "${REPO_DIR}/requirements-ascend.txt"
if [[ "${INSTALL_MOONCAKE}" -eq 1 ]]; then
  extra_idx_args=()
  for url in ${ASCEND_PIP_EXTRA_INDEX_URL}; do
    extra_idx_args+=(--extra-index-url "${url}")
  done
  run_cmd "${VENV_PIP}" install "${extra_idx_args[@]}" "mooncake-transfer-engine-npu==${MOONCAKE_NPU_VERSION}"
fi

step "7. Build Vendor Operators (SHMEM, DeepSelect, FlashMLA, DeepEP-Ascend, DeepGEMM-Ascend) & DeepInfer"
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[dry-run] mkdir -p ${LOG_DIR} ${WHEEL_DIR}"
  echo "[dry-run] (cd ${REPO_DIR} && DEEPINFER_ACCELERATOR=ascend MAX_JOBS=${MAX_JOBS} WHEEL_DIR=${WHEEL_DIR} bash ./scripts/build_vendor.sh) 2>&1 | tee -a ${BUILD_LOG}"
  echo "[dry-run] (cd ${REPO_DIR} && DEEPINFER_ACCELERATOR=ascend MAX_JOBS=${MAX_JOBS} bash ./scripts/build.sh build) 2>&1 | tee -a ${BUILD_LOG}"
else
  mkdir -p "${LOG_DIR}" "${WHEEL_DIR}"
  export DEEPINFER_ACCELERATOR="ascend"
  export MAX_JOBS
  export WHEEL_DIR
  # With `set -o pipefail`, any failure in build_vendor.sh or build.sh aborts
  # immediately even when piped through `tee`.
  (
    cd "${REPO_DIR}"
    bash ./scripts/build_vendor.sh
    bash ./scripts/build.sh build
  ) 2>&1 | tee -a "${BUILD_LOG}"
fi

step "8. Strict Post-Build Verification"
VERIFY_PY='
import importlib, importlib.metadata, sys
modules = ["deepinfer", "deepinfer._C", "deep_gemm", "deep_ep", "deep_select", "flash_mla", "shmem"]
if int(sys.argv[1]) == 1:
    modules.append("mooncake")
failed = []
for mod in modules:
    try:
        importlib.import_module(mod)
        print(f"[verify] OK: import {mod}")
    except Exception as exc:
        print(f"[verify] FAIL: import {mod} -> {exc!r}", file=sys.stderr)
        failed.append(mod)
for pkg in ("torch", "torch-npu", "triton", "cann-shmem"):
    try:
        print(f"[verify] pkg {pkg}=={importlib.metadata.version(pkg)}")
    except importlib.metadata.PackageNotFoundError:
        print(f"[verify] FAIL: package {pkg} not installed", file=sys.stderr)
        failed.append(pkg)
if failed:
    raise SystemExit(f"Verification failed for: {failed}")
'
if [[ "${SKIP_VERIFY}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] verification skipped (--skip-verify)"
else
  run_cmd "${VENV_PYTHON}" -c "${VERIFY_PY}" "${INSTALL_MOONCAKE}"
fi

echo
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[build_deepinfer_a5] dry-run complete (no changes made)"
else
  echo "[build_deepinfer_a5] build & verification succeeded (log: ${BUILD_LOG})"
  echo "[build_deepinfer_a5] before running inference, execute: source ${KIT_DIR}/env_a5_jit.sh"
fi
