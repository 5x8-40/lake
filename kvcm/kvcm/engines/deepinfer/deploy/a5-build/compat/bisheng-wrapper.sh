#!/usr/bin/env bash
# Build-time wrapper around Ascend `bisheng` (Clang 15.0.5).
#
# Injects:
#   1. --gcc-toolchain=<dir> (from LAKE_BISHENG_GCC_TOOLCHAIN or
#      DG_BISHENG_GCC_TOOLCHAIN) so bisheng resolves GCC >= 13 libstdc++
#      (fixes missing std::format in DeepSelect/csrc/api.cpp).
#   2. -include <bisheng_stl_pair_shim.h> (from LAKE_BISHENG_SHIM_H or
#      DG_BISHENG_COMPAT_INCLUDE) on C++/AscendC compile invocations (fixes
#      stl_pair.h C++20 redeclaration error under Clang 15.0.5).
#   3. Optional -DDEEP_GEMM_NUM_AI_CORES=<28|32> when
#      LAKE_BISHENG_INJECT_AI_CORES=1 and A5_AI_CORES is set.
#   4. Optional -Wl,--allow-shlib-undefined on link invocations when
#      LAKE_BISHENG_ALLOW_SHLIB_UNDEFINED=1.
#
# Never mutates system headers or CANN installation files.
set -euo pipefail

resolve_real_bisheng() {
  local self_real candidate cand_real dir
  self_real=$(realpath "${BASH_SOURCE[0]}")

  if [[ -n "${LAKE_REAL_BISHENG:-}" ]]; then
    if [[ ! -x "${LAKE_REAL_BISHENG}" ]]; then
      echo "[bisheng-wrapper] ERROR: LAKE_REAL_BISHENG is not executable: ${LAKE_REAL_BISHENG}" >&2
      return 1
    fi
    cand_real=$(realpath "${LAKE_REAL_BISHENG}")
    if [[ "${cand_real}" == "${self_real}" ]]; then
      echo "[bisheng-wrapper] ERROR: LAKE_REAL_BISHENG points to wrapper itself: ${LAKE_REAL_BISHENG}" >&2
      return 1
    fi
    printf '%s\n' "${LAKE_REAL_BISHENG}"
    return 0
  fi

  if [[ -n "${ASCEND_HOME_PATH:-}" && -x "${ASCEND_HOME_PATH}/bin/bisheng" ]]; then
    cand_real=$(realpath "${ASCEND_HOME_PATH}/bin/bisheng")
    if [[ "${cand_real}" != "${self_real}" ]]; then
      printf '%s\n' "${ASCEND_HOME_PATH}/bin/bisheng"
      return 0
    fi
  fi

  IFS=':' read -r -a path_dirs <<< "${PATH:-}"
  for dir in "${path_dirs[@]}"; do
    [[ -z "${dir}" ]] && continue
    candidate="${dir}/bisheng"
    if [[ -x "${candidate}" ]]; then
      cand_real=$(realpath "${candidate}")
      if [[ "${cand_real}" != "${self_real}" ]]; then
        printf '%s\n' "${candidate}"
        return 0
      fi
    fi
  done

  echo "[bisheng-wrapper] ERROR: cannot locate real bisheng binary (set LAKE_REAL_BISHENG or ASCEND_HOME_PATH)" >&2
  return 1
}

REAL_BISHENG=$(resolve_real_bisheng)

# Pass through version/help probes verbatim so CMake / build scripts see exact output.
for arg in "$@"; do
  case "${arg}" in
    --version|-v|-V|-dumpversion|--help)
      exec "${REAL_BISHENG}" "$@"
      ;;
  esac
done

has_gcc_toolchain=0
has_shim_include=0
has_allow_shlib_undef=0
has_core_macro=0
is_pure_c=0
is_compile_only=0
has_cxx_or_asc_source=0
has_link_input=0
is_shared_link=0

prev_arg=""
for arg in "$@"; do
  if [[ "${prev_arg}" == "-x" ]]; then
    case "${arg}" in
      c|c-header|cpp-output) is_pure_c=1 ;;
      c++|asc|cce|cuda) has_cxx_or_asc_source=1 ;;
    esac
  fi
  if [[ "${prev_arg}" == "-include" && "${arg}" == *"bisheng_stl_pair_shim.h" ]]; then
    has_shim_include=1
  fi

  case "${arg}" in
    --gcc-toolchain|--gcc-toolchain=*)
      has_gcc_toolchain=1
      ;;
    -xc|-xc-header)
      is_pure_c=1
      ;;
    -xc++|-xasc|-xcce)
      has_cxx_or_asc_source=1
      ;;
    -c|-S|-E|-fsyntax-only)
      is_compile_only=1
      ;;
    -shared)
      is_shared_link=1
      ;;
    -Wl,*--allow-shlib-undefined*)
      has_allow_shlib_undef=1
      ;;
    -DDEEP_GEMM_NUM_AI_CORES=*)
      has_core_macro=1
      ;;
    *.cpp|*.cc|*.cxx|*.C|*.hpp|*.asc|*.cce|*.cu)
      has_cxx_or_asc_source=1
      ;;
    *.c)
      is_pure_c=1
      ;;
    *.o|*.a|*.so|*.so.*)
      has_link_input=1
      ;;
  esac
  prev_arg="${arg}"
done

extra_args=()

toolchain="${LAKE_BISHENG_GCC_TOOLCHAIN:-${DG_BISHENG_GCC_TOOLCHAIN:-}}"
if [[ -n "${toolchain}" && "${has_gcc_toolchain}" -eq 0 ]]; then
  extra_args+=("--gcc-toolchain=${toolchain}")
fi

shim="${LAKE_BISHENG_SHIM_H:-${DG_BISHENG_COMPAT_INCLUDE:-}}"
# Only inject C++20 shim when compiling C++/AscendC sources (never on pure C or link-only calls).
if [[ -n "${shim}" && "${has_shim_include}" -eq 0 && "${is_pure_c}" -eq 0 ]]; then
  if [[ "${has_cxx_or_asc_source}" -eq 1 || ( "${is_compile_only}" -eq 1 && "${has_link_input}" -eq 0 ) ]]; then
    if [[ ! -f "${shim}" ]]; then
      echo "[bisheng-wrapper] ERROR: shim header does not exist: ${shim}" >&2
      exit 1
    fi
    extra_args+=("-include" "${shim}")
  fi
fi

if [[ "${LAKE_BISHENG_INJECT_AI_CORES:-0}" == "1" && -n "${A5_AI_CORES:-}" && "${has_core_macro}" -eq 0 && "${is_pure_c}" -eq 0 ]]; then
  if [[ "${has_cxx_or_asc_source}" -eq 1 || "${is_compile_only}" -eq 1 ]]; then
    extra_args+=("-DDEEP_GEMM_NUM_AI_CORES=${A5_AI_CORES}")
  fi
fi

# Link-only or compile+link invocations may need --allow-shlib-undefined for glibc >= 2.34.
if [[ "${LAKE_BISHENG_ALLOW_SHLIB_UNDEFINED:-0}" == "1" && "${is_compile_only}" -eq 0 && "${has_allow_shlib_undef}" -eq 0 ]]; then
  if [[ "${is_shared_link}" -eq 1 || "${has_link_input}" -eq 1 || "${has_cxx_or_asc_source}" -eq 1 || "${is_pure_c}" -eq 1 ]]; then
    extra_args+=("-Wl,--allow-shlib-undefined")
  fi
fi

if [[ "${LAKE_BISHENG_WRAPPER_TRACE:-0}" == "1" ]]; then
  printf '[bisheng-wrapper] exec:' >&2
  printf ' %q' "${REAL_BISHENG}" "${extra_args[@]}" "$@" >&2
  printf '\n' >&2
fi

exec "${REAL_BISHENG}" "${extra_args[@]}" "$@"
