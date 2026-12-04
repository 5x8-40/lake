#!/usr/bin/env bash
# Export Ascend A5 (950DT) build & runtime DeepGEMM JIT environment variables.
#
# Intended usage (sourced in interactive shells or build/run launchers):
#   source env_a5_jit.sh
#   source env_a5_jit.sh --ai-cores 28
#   export A5_AI_CORES=28 && source env_a5_jit.sh
#
# Inspection usage (executed directly, does not modify caller environment):
#   bash env_a5_jit.sh --print-exports
#
# NOTE: Because this file is SOURCED, do NOT enable `set -e` / `set -u` at top
# level (they would leak into the caller's interactive shell). Guard every
# variable explicitly and report failures via `return 1` (or `exit 1`).

_lake_a5_is_sourced() {
  [[ "${BASH_SOURCE[0]}" != "$0" ]]
}

_lake_a5_fail() {
  echo "[env_a5_jit] ERROR: $*" >&2
  if _lake_a5_is_sourced; then
    return 1
  fi
  exit 1
}

_lake_a5_detect_ascend_home() {
  if [[ -n "${ASCEND_HOME_PATH:-}" ]]; then
    printf '%s\n' "${ASCEND_HOME_PATH}"
    return 0
  fi
  if [[ -n "${ASCEND_TOOLKIT_HOME:-}" ]]; then
    printf '%s\n' "${ASCEND_TOOLKIT_HOME}"
    return 0
  fi
  local cand
  for cand in \
    /usr/local/Ascend/cann \
    /usr/local/Ascend/ascend-toolkit/latest \
    /usr/local/Ascend/cann-9.3.0 \
    /usr/local/Ascend/cann-9.3.0-beta.1; do
    if [[ -d "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  return 0
}

_lake_a5_detect_gcc_toolchain() {
  if [[ -n "${DG_BISHENG_GCC_TOOLCHAIN:-}" ]]; then
    printf '%s\n' "${DG_BISHENG_GCC_TOOLCHAIN}"
    return 0
  fi
  local cand
  for cand in \
    /opt/openEuler/gcc-toolset-14/root/usr \
    /opt/openEuler/gcc-toolset-13/root/usr \
    /opt/rh/gcc-toolset-14/root/usr \
    /opt/rh/gcc-toolset-13/root/usr; do
    if [[ -d "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done

  local gcc_bin gcc_major
  for gcc_bin in gcc-14 gcc-13 gcc; do
    if command -v "${gcc_bin}" >/dev/null 2>&1; then
      gcc_major=$("${gcc_bin}" -dumpversion 2>/dev/null | cut -d. -f1)
      if [[ "${gcc_major}" =~ ^[0-9]+$ && "${gcc_major}" -ge 13 ]]; then
        printf '%s\n' "/usr"
        return 0
      fi
    fi
  done
  return 0
}

_lake_a5_main() {
  local print_exports=0
  local quiet=0
  local cli_ai_cores=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --print-exports) print_exports=1; shift ;;
      --quiet|-q) quiet=1; shift ;;
      --ai-cores)
        if [[ $# -lt 2 ]]; then
          echo "[env_a5_jit] ERROR: --ai-cores requires 28 or 32" >&2
          return 1
        fi
        cli_ai_cores="$2"
        shift 2
        ;;
      --help|-h)
        cat <<'EOF'
Usage:
  source env_a5_jit.sh [--ai-cores 28|32] [--quiet]
  bash env_a5_jit.sh --print-exports [--ai-cores 28|32]

Environment inputs:
  A5_AI_CORES                 Target Ascend 950DT AI core count: 32 (default) or 28
  ASCEND_HOME_PATH            CANN 9.3 root (auto-detected if unset)
  DG_BISHENG_GCC_TOOLCHAIN    GCC >= 13 toolchain prefix for bisheng JIT (auto-detected)
  DG_BISHENG_COMPAT_INCLUDE   Path to bisheng_stl_pair_shim.h (defaults to kit compat/)
  DG_BISHENG_EXTRA_FLAGS      Optional extra whitespace-separated flags for DeepGEMM JIT
  ASCEND_NPU_ARCH             Default: dav-3510
  TASK_QUEUE_ENABLE           Default: 0 (matches DeepInfer@68f0edbe)
EOF
        return 0
        ;;
      *)
        echo "[env_a5_jit] ERROR: unknown argument: $1" >&2
        return 1
        ;;
    esac
  done

  local kit_dir
  kit_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

  local ai_cores="${cli_ai_cores:-${A5_AI_CORES:-32}}"
  case "${ai_cores}" in
    28|32) ;;
    *)
      echo "[env_a5_jit] ERROR: unsupported A5_AI_CORES='${ai_cores}' (expected 28 or 32)" >&2
      return 1
      ;;
  esac

  local compat_include="${DG_BISHENG_COMPAT_INCLUDE:-${kit_dir}/compat/bisheng_stl_pair_shim.h}"
  if [[ ! -f "${compat_include}" ]]; then
    echo "[env_a5_jit] ERROR: compat shim header not found: ${compat_include}" >&2
    return 1
  fi

  local ascend_home
  ascend_home=$(_lake_a5_detect_ascend_home)

  local gcc_toolchain
  gcc_toolchain=$(_lake_a5_detect_gcc_toolchain)
  if [[ -z "${gcc_toolchain}" && "${quiet}" -eq 0 ]]; then
    echo "[env_a5_jit] WARN: GCC >= 13 toolchain not auto-detected; set DG_BISHENG_GCC_TOOLCHAIN explicitly" >&2
  fi

  local extra_flags="${DG_BISHENG_EXTRA_FLAGS:-}"
  if [[ "${ai_cores}" == "28" && "${extra_flags}" != *"-DDEEP_GEMM_NUM_AI_CORES="* ]]; then
    extra_flags="${extra_flags:+${extra_flags} }-DDEEP_GEMM_NUM_AI_CORES=28"
  fi

  export DEEPINFER_ACCELERATOR="ascend"
  export ASCEND_NPU_ARCH="${ASCEND_NPU_ARCH:-dav-3510}"
  export A5_AI_CORES="${ai_cores}"
  export DEEP_GEMM_NUM_AI_CORES="${ai_cores}"
  export DG_BISHENG_COMPAT_INCLUDE="${compat_include}"
  export LAKE_BISHENG_SHIM_H="${compat_include}"
  export TASK_QUEUE_ENABLE="${TASK_QUEUE_ENABLE:-0}"
  export TILELANG_DEFAULT_TARGET="${TILELANG_DEFAULT_TARGET:-ascend}"
  export PYTHONHASHSEED="${PYTHONHASHSEED:-0}"

  if [[ -n "${ascend_home}" ]]; then
    export ASCEND_HOME_PATH="${ascend_home}"
  fi
  if [[ -n "${gcc_toolchain}" ]]; then
    export DG_BISHENG_GCC_TOOLCHAIN="${gcc_toolchain}"
    export LAKE_BISHENG_GCC_TOOLCHAIN="${gcc_toolchain}"
  fi
  if [[ -n "${extra_flags}" ]]; then
    export DG_BISHENG_EXTRA_FLAGS="${extra_flags}"
  fi

  if [[ "${print_exports}" -eq 1 ]]; then
    printf 'export DEEPINFER_ACCELERATOR=%q\n' "${DEEPINFER_ACCELERATOR}"
    printf 'export ASCEND_NPU_ARCH=%q\n' "${ASCEND_NPU_ARCH}"
    printf 'export A5_AI_CORES=%q\n' "${A5_AI_CORES}"
    printf 'export DEEP_GEMM_NUM_AI_CORES=%q\n' "${DEEP_GEMM_NUM_AI_CORES}"
    printf 'export DG_BISHENG_COMPAT_INCLUDE=%q\n' "${DG_BISHENG_COMPAT_INCLUDE}"
    printf 'export LAKE_BISHENG_SHIM_H=%q\n' "${LAKE_BISHENG_SHIM_H}"
    [[ -n "${ASCEND_HOME_PATH:-}" ]] && printf 'export ASCEND_HOME_PATH=%q\n' "${ASCEND_HOME_PATH}"
    [[ -n "${DG_BISHENG_GCC_TOOLCHAIN:-}" ]] && printf 'export DG_BISHENG_GCC_TOOLCHAIN=%q\n' "${DG_BISHENG_GCC_TOOLCHAIN}"
    [[ -n "${LAKE_BISHENG_GCC_TOOLCHAIN:-}" ]] && printf 'export LAKE_BISHENG_GCC_TOOLCHAIN=%q\n' "${LAKE_BISHENG_GCC_TOOLCHAIN}"
    [[ -n "${DG_BISHENG_EXTRA_FLAGS:-}" ]] && printf 'export DG_BISHENG_EXTRA_FLAGS=%q\n' "${DG_BISHENG_EXTRA_FLAGS}"
    printf 'export TASK_QUEUE_ENABLE=%q\n' "${TASK_QUEUE_ENABLE}"
    printf 'export TILELANG_DEFAULT_TARGET=%q\n' "${TILELANG_DEFAULT_TARGET}"
    printf 'export PYTHONHASHSEED=%q\n' "${PYTHONHASHSEED}"
  elif [[ "${quiet}" -eq 0 ]]; then
    echo "[env_a5_jit] DEEPINFER_ACCELERATOR=${DEEPINFER_ACCELERATOR} ASCEND_NPU_ARCH=${ASCEND_NPU_ARCH} A5_AI_CORES=${A5_AI_CORES}"
    echo "[env_a5_jit] ASCEND_HOME_PATH=${ASCEND_HOME_PATH:-<unset>}"
    echo "[env_a5_jit] DG_BISHENG_GCC_TOOLCHAIN=${DG_BISHENG_GCC_TOOLCHAIN:-<unset>}"
    echo "[env_a5_jit] DG_BISHENG_COMPAT_INCLUDE=${DG_BISHENG_COMPAT_INCLUDE}"
    echo "[env_a5_jit] DG_BISHENG_EXTRA_FLAGS=${DG_BISHENG_EXTRA_FLAGS:-<unset>}"
    echo "[env_a5_jit] TASK_QUEUE_ENABLE=${TASK_QUEUE_ENABLE} TILELANG_DEFAULT_TARGET=${TILELANG_DEFAULT_TARGET}"
  fi
  return 0
}

if ! _lake_a5_main "$@"; then
  _lake_a5_fail "failed to initialize Ascend A5 JIT environment"
fi
