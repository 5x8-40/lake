#!/usr/bin/env bash
# Ascend A5 (950DT) preflight check for DeepInfer source builds & Mooncake DRAM.
#
# Checks:
#   1. CPU architecture == aarch64
#   2. CANN 9.3 installation (ASCEND_HOME_PATH / version info / bisheng)
#   3. GCC >= 13 (catches Ubuntu 22.04 / vllm-ascend:v0.34.0rc1-a5 GCC 11 trap)
#   4. Python 3.12
#   5. triton == 3.7.1 (catches vllm-ascend explicit `pip uninstall -y triton`)
#   6. mooncake-transfer-engine-npu == 0.3.14.post1
#   7. System RAM and free disk space headroom
#
# Supports `--mock` mode (with MOCK_* env vars) for offline CI verification.
set -euo pipefail

MOCK_MODE=0
JSON_OUT=0
PRE_VENV=0
SKIP_MOONCAKE=0
ALLOW_NON_AARCH64=0
STRICT_HARDWARE=0

PYTHON_BIN="${PYTHON_BIN:-python3}"
GCC_BIN="${GCC_BIN:-}"
CHECK_DIR="${CHECK_DIR:-$PWD}"
MIN_MEM_GIB="${MIN_MEM_GIB:-64}"
MIN_DISK_GIB="${MIN_DISK_GIB:-100}"
REQUIRED_CANN_PREFIX="${REQUIRED_CANN_PREFIX:-9.3}"
REQUIRED_GCC_MAJOR="${REQUIRED_GCC_MAJOR:-13}"
REQUIRED_PYTHON_PREFIX="${REQUIRED_PYTHON_PREFIX:-3.12}"
REQUIRED_TRITON_VERSION="${REQUIRED_TRITON_VERSION:-3.7.1}"
REQUIRED_MOONCAKE_VERSION="${REQUIRED_MOONCAKE_VERSION:-0.3.14.post1}"

usage() {
  cat <<'EOF'
Usage: preflight_check.sh [options]

Options:
  --mock                      Use MOCK_* environment values instead of live host probes (for CI)
  --json                      Emit machine-readable JSON summary to stdout
  --pre-venv                  Treat missing triton/mooncake as WARN (for checks before venv setup)
  --skip-mooncake             Skip mooncake-transfer-engine-npu version gate
  --allow-non-aarch64         Downgrade non-aarch64 arch check from FAIL to WARN
  --strict-hardware           Require /dev/davinci* and /dev/uburma device nodes to pass
  --python <bin>              Python executable to inspect (default: python3)
  --gcc <bin>                 GCC executable to inspect (default: auto-detect gcc-14/gcc-13/gcc)
  --check-dir <dir>           Directory for disk headroom check (default: $PWD)
  --min-mem-gib <N>           Minimum RAM in GiB (default: 64)
  --min-disk-gib <N>          Minimum free disk in GiB (default: 100)
  -h, --help                  Show this help

Mock environment overrides (only active with --mock):
  MOCK_ARCH                   Default: aarch64
  MOCK_CANN_VERSION           Default: 9.3.0
  MOCK_GCC_VERSION            Default: 13.3.0
  MOCK_PYTHON_VERSION         Default: 3.12.13
  MOCK_TRITON_VERSION         Default: 3.7.1
  MOCK_MOONCAKE_VERSION       Default: 0.3.14.post1
  MOCK_MEM_GIB                Default: 256
  MOCK_DISK_GIB               Default: 500
  MOCK_AI_CORES               Default: 32
  MOCK_NPU_DEVICES            Default: 8
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mock) MOCK_MODE=1; shift ;;
    --json) JSON_OUT=1; shift ;;
    --pre-venv) PRE_VENV=1; shift ;;
    --skip-mooncake) SKIP_MOONCAKE=1; shift ;;
    --allow-non-aarch64) ALLOW_NON_AARCH64=1; shift ;;
    --strict-hardware) STRICT_HARDWARE=1; shift ;;
    --python)
      [[ $# -ge 2 ]] || { echo "[preflight] ERROR: --python requires a value" >&2; exit 2; }
      PYTHON_BIN="$2"; shift 2 ;;
    --gcc)
      [[ $# -ge 2 ]] || { echo "[preflight] ERROR: --gcc requires a value" >&2; exit 2; }
      GCC_BIN="$2"; shift 2 ;;
    --check-dir)
      [[ $# -ge 2 ]] || { echo "[preflight] ERROR: --check-dir requires a value" >&2; exit 2; }
      CHECK_DIR="$2"; shift 2 ;;
    --min-mem-gib)
      [[ $# -ge 2 ]] || { echo "[preflight] ERROR: --min-mem-gib requires a value" >&2; exit 2; }
      MIN_MEM_GIB="$2"; shift 2 ;;
    --min-disk-gib)
      [[ $# -ge 2 ]] || { echo "[preflight] ERROR: --min-disk-gib requires a value" >&2; exit 2; }
      MIN_DISK_GIB="$2"; shift 2 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[preflight] ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

PASS_COUNT=0
WARN_COUNT=0
FAIL_COUNT=0
declare -a RESULTS=()

record_result() {
  local status="$1" name="$2" actual="$3" expected="$4" hint="$5"
  case "${status}" in
    PASS) PASS_COUNT=$((PASS_COUNT + 1)) ;;
    WARN) WARN_COUNT=$((WARN_COUNT + 1)) ;;
    FAIL) FAIL_COUNT=$((FAIL_COUNT + 1)) ;;
  esac
  RESULTS+=("${status}|${name}|${actual}|${expected}|${hint}")
  if [[ "${JSON_OUT}" -eq 0 ]]; then
    printf '[%-4s] %-28s actual=%-22s expected=%-18s %s\n' \
      "${status}" "${name}" "${actual}" "${expected}" "${hint}"
  fi
}

probe_arch() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_ARCH:-aarch64}"
  else
    uname -m
  fi
}

probe_cann_version() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_CANN_VERSION:-9.3.0}"
    return 0
  fi

  local ascend_home="${ASCEND_HOME_PATH:-${ASCEND_TOOLKIT_HOME:-}}"
  if [[ -z "${ascend_home}" ]]; then
    local cand
    for cand in \
      /usr/local/Ascend/cann \
      /usr/local/Ascend/ascend-toolkit/latest \
      /usr/local/Ascend/cann-9.3.0 \
      /usr/local/Ascend/cann-9.3.0-beta.1; do
      if [[ -d "${cand}" ]]; then
        ascend_home="${cand}"
        break
      fi
    done
  fi
  if [[ -z "${ascend_home}" || ! -d "${ascend_home}" ]]; then
    echo "missing"
    return 0
  fi

  local ver="" f
  for f in \
    "${ascend_home}/ascend_toolkit_install.info" \
    "${ascend_home}/aarch64-linux/ascend_toolkit_install.info" \
    "${ascend_home}/version.cfg" \
    "${ascend_home}/version.info"; do
    if [[ -f "${f}" ]]; then
      ver=$(grep -Eo '9\.[0-9]+\.[0-9]+([-.][A-Za-z0-9_.]+)?' "${f}" | head -n1 || true)
      [[ -n "${ver}" ]] && break
    fi
  done
  if [[ -z "${ver}" ]]; then
    ver=$(printf '%s\n' "${ascend_home}" | grep -Eo '9\.[0-9]+\.[0-9]+([-.][A-Za-z0-9_.]+)?' | head -n1 || true)
  fi
  if [[ -z "${ver}" && -x "${ascend_home}/bin/bisheng" ]]; then
    ver="unknown-with-bisheng"
  fi
  printf '%s\n' "${ver:-missing}"
}

probe_gcc_version() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_GCC_VERSION:-13.3.0}"
    return 0
  fi

  local candidate="${GCC_BIN}"
  if [[ -z "${candidate}" ]]; then
    local bin
    for bin in gcc-14 gcc-13 gcc; do
      if command -v "${bin}" >/dev/null 2>&1; then
        candidate="${bin}"
        break
      fi
    done
  fi
  if [[ -z "${candidate}" ]] || ! command -v "${candidate}" >/dev/null 2>&1; then
    echo "missing"
    return 0
  fi
  "${candidate}" -dumpfullversion -dumpversion 2>/dev/null | head -n1 || echo "missing"
}

probe_python_version() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_PYTHON_VERSION:-3.12.13}"
    return 0
  fi
  if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "missing"
    return 0
  fi
  "${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || echo "missing"
}

probe_py_pkg_version() {
  local pkg="$1" mock_val="$2"
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${mock_val}"
    return 0
  fi
  if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "missing"
    return 0
  fi
  "${PYTHON_BIN}" - "${pkg}" <<'PY' 2>/dev/null || echo "missing"
import importlib.metadata, sys
pkg = sys.argv[1]
try:
    print(importlib.metadata.version(pkg))
except importlib.metadata.PackageNotFoundError:
    print("missing")
PY
}

probe_mem_gib() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_MEM_GIB:-256}"
    return 0
  fi
  if [[ -r /proc/meminfo ]]; then
    awk '/^MemTotal:/ { printf "%d\n", int($2 / 1024 / 1024) }' /proc/meminfo
  else
    echo "0"
  fi
}

probe_disk_gib() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_DISK_GIB:-500}"
    return 0
  fi
  local dir="${CHECK_DIR}"
  [[ -d "${dir}" ]] || dir="."
  df -BG --output=avail "${dir}" 2>/dev/null | tail -n1 | tr -dc '0-9' || echo "0"
}

probe_ai_cores() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_AI_CORES:-32}"
    return 0
  fi
  local ascend_home="${ASCEND_HOME_PATH:-/usr/local/Ascend/cann}"
  local ini
  for ini in "${ascend_home}"/*-linux/data/platform_config/Ascend950*.ini; do
    if [[ -f "${ini}" ]]; then
      local cores
      cores=$(awk -F= '/^ai_core_cnt[[:space:]]*=/ { gsub(/[^0-9]/, "", $2); print $2; exit }' "${ini}")
      if [[ -n "${cores}" ]]; then
        printf '%s\n' "${cores}"
        return 0
      fi
    fi
  done
  echo "unknown"
}

probe_npu_devices() {
  if [[ "${MOCK_MODE}" -eq 1 ]]; then
    printf '%s\n' "${MOCK_NPU_DEVICES:-8}"
    return 0
  fi
  local count=0 dev
  for dev in /dev/davinci[0-9]*; do
    [[ -e "${dev}" ]] && count=$((count + 1))
  done
  printf '%s\n' "${count}"
}

# 1. Architecture check
arch=$(probe_arch)
if [[ "${arch}" == "aarch64" ]]; then
  record_result "PASS" "arch" "${arch}" "aarch64" ""
elif [[ "${ALLOW_NON_AARCH64}" -eq 1 ]]; then
  record_result "WARN" "arch" "${arch}" "aarch64" "DeepInfer Ascend officially requires aarch64"
else
  record_result "FAIL" "arch" "${arch}" "aarch64" "Use an aarch64 Ascend 950 host/container"
fi

# 2. CANN 9.3 check
cann_ver=$(probe_cann_version)
if [[ "${cann_ver}" == "${REQUIRED_CANN_PREFIX}"* ]]; then
  if [[ "${cann_ver}" == *beta* ]]; then
    record_result "WARN" "cann" "${cann_ver}" "${REQUIRED_CANN_PREFIX}.x" "beta CANN: enable 02-shmem-lld patch and verify host driver/HIXL ABI"
  else
    record_result "PASS" "cann" "${cann_ver}" "${REQUIRED_CANN_PREFIX}.x" ""
  fi
else
  record_result "FAIL" "cann" "${cann_ver}" "${REQUIRED_CANN_PREFIX}.x" "Install CANN 9.3 and source set_env.sh (DeepGEMM-Ascend requires 9.3.0)"
fi

# 3. GCC >= 13 check
gcc_ver=$(probe_gcc_version)
gcc_major="${gcc_ver%%.*}"
if [[ "${gcc_major}" =~ ^[0-9]+$ && "${gcc_major}" -ge "${REQUIRED_GCC_MAJOR}" ]]; then
  record_result "PASS" "gcc" "${gcc_ver}" ">=${REQUIRED_GCC_MAJOR}" ""
else
  record_result "FAIL" "gcc" "${gcc_ver}" ">=${REQUIRED_GCC_MAJOR}" "Install gcc-13/gcc-14 (vllm-ascend:v0.34.0rc1-a5 defaults to GCC 11)"
fi

# 4. Python 3.12 check
py_ver=$(probe_python_version)
if [[ "${py_ver}" == "${REQUIRED_PYTHON_PREFIX}."* ]]; then
  record_result "PASS" "python" "${py_ver}" "${REQUIRED_PYTHON_PREFIX}.x" ""
else
  record_result "FAIL" "python" "${py_ver}" "${REQUIRED_PYTHON_PREFIX}.x" "Create a clean Python 3.12 venv for DeepInfer"
fi

# 5. triton == 3.7.1 check
triton_ver=$(probe_py_pkg_version "triton" "${MOCK_TRITON_VERSION:-3.7.1}")
if [[ "${triton_ver}" == "${REQUIRED_TRITON_VERSION}" ]]; then
  record_result "PASS" "triton" "${triton_ver}" "${REQUIRED_TRITON_VERSION}" ""
elif [[ "${PRE_VENV}" -eq 1 && "${triton_ver}" == "missing" ]]; then
  record_result "WARN" "triton" "${triton_ver}" "${REQUIRED_TRITON_VERSION}" "Will be installed into venv from requirements-ascend.txt"
else
  record_result "FAIL" "triton" "${triton_ver}" "${REQUIRED_TRITON_VERSION}" "Install triton==3.7.1 (DeepSelect/setup.py imports triton; vllm-ascend uninstalls it)"
fi

# 6. mooncake-transfer-engine-npu == 0.3.14.post1 check
if [[ "${SKIP_MOONCAKE}" -eq 1 ]]; then
  record_result "WARN" "mooncake-npu" "skipped" "${REQUIRED_MOONCAKE_VERSION}" "Skipped via --skip-mooncake"
else
  mc_ver=$(probe_py_pkg_version "mooncake-transfer-engine-npu" "${MOCK_MOONCAKE_VERSION:-0.3.14.post1}")
  if [[ "${mc_ver}" == "${REQUIRED_MOONCAKE_VERSION}" ]]; then
    record_result "PASS" "mooncake-npu" "${mc_ver}" "${REQUIRED_MOONCAKE_VERSION}" ""
  elif [[ "${PRE_VENV}" -eq 1 && "${mc_ver}" == "missing" ]]; then
    record_result "WARN" "mooncake-npu" "${mc_ver}" "${REQUIRED_MOONCAKE_VERSION}" "Install mooncake-transfer-engine-npu==${REQUIRED_MOONCAKE_VERSION} in venv"
  else
    record_result "FAIL" "mooncake-npu" "${mc_ver}" "${REQUIRED_MOONCAKE_VERSION}" "pip install mooncake-transfer-engine-npu==${REQUIRED_MOONCAKE_VERSION}"
  fi
fi

# 7. Memory & Disk headroom
mem_gib=$(probe_mem_gib)
if [[ "${mem_gib}" =~ ^[0-9]+$ && "${mem_gib}" -ge "${MIN_MEM_GIB}" ]]; then
  record_result "PASS" "memory_gib" "${mem_gib}" ">=${MIN_MEM_GIB}" ""
else
  record_result "FAIL" "memory_gib" "${mem_gib}" ">=${MIN_MEM_GIB}" "Insufficient host RAM for parallel C++/AscendC build & staging"
fi

disk_gib=$(probe_disk_gib)
if [[ "${disk_gib}" =~ ^[0-9]+$ && "${disk_gib}" -ge "${MIN_DISK_GIB}" ]]; then
  record_result "PASS" "disk_free_gib" "${disk_gib}" ">=${MIN_DISK_GIB}" ""
else
  record_result "FAIL" "disk_free_gib" "${disk_gib}" ">=${MIN_DISK_GIB}" "Free space on ${CHECK_DIR} below ${MIN_DISK_GIB} GiB (wheels + JIT cache + weights)"
fi

# 8. Advisory hardware telemetry (AI core count & NPU devices)
ai_cores=$(probe_ai_cores)
if [[ "${ai_cores}" == "28" ]]; then
  record_result "WARN" "ascend_ai_cores" "${ai_cores}" "28 or 32" "28-core 950DT detected: build with --ai-cores 28"
elif [[ "${ai_cores}" == "32" ]]; then
  record_result "PASS" "ascend_ai_cores" "${ai_cores}" "28 or 32" "32-core 950DT detected: use default --ai-cores 32"
else
  record_result "WARN" "ascend_ai_cores" "${ai_cores}" "28 or 32" "Verify platform_config/*.ini on A5 host before choosing --ai-cores 28|32"
fi

npu_devs=$(probe_npu_devices)
if [[ "${npu_devs}" =~ ^[0-9]+$ && "${npu_devs}" -gt 0 ]]; then
  record_result "PASS" "npu_devices" "${npu_devs}" ">=1" ""
elif [[ "${STRICT_HARDWARE}" -eq 1 ]]; then
  record_result "FAIL" "npu_devices" "${npu_devs}" ">=1" "No /dev/davinci* device nodes mounted into container"
else
  record_result "WARN" "npu_devices" "${npu_devs}" ">=1" "No /dev/davinci* found (OK for build-only / offline check)"
fi

if [[ "${JSON_OUT}" -eq 1 ]]; then
  python3 - "${MOCK_MODE}" "${PASS_COUNT}" "${WARN_COUNT}" "${FAIL_COUNT}" "${RESULTS[@]}" <<'PY'
import json, sys
mock_mode = bool(int(sys.argv[1]))
passed, warned, failed = map(int, sys.argv[2:5])
checks = []
for row in sys.argv[5:]:
    status, name, actual, expected, hint = row.split("|", 4)
    checks.append({
        "name": name,
        "status": status,
        "actual": actual,
        "expected": expected,
        "hint": hint,
    })
print(json.dumps({
    "mock": mock_mode,
    "ok": failed == 0,
    "summary": {"pass": passed, "warn": warned, "fail": failed},
    "checks": checks,
}, indent=2))
PY
else
  echo "--------------------------------------------------------------------------------"
  echo "[preflight] mock=${MOCK_MODE} pass=${PASS_COUNT} warn=${WARN_COUNT} fail=${FAIL_COUNT}"
fi

[[ "${FAIL_COUNT}" -eq 0 ]]
