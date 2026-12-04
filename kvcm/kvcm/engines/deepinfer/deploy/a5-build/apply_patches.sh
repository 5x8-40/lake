#!/usr/bin/env bash
# Auditable, toggleable patch manager for DeepInfer Ascend A5 (CANN 9.3).
#
# Manages the 4 documented A5 build/JIT patches:
#   01-deepgemm-bisheng-jit-env.patch     -> vendor/DeepGEMM-Ascend
#   02-shmem-lld-glibc-private.patch      -> DeepInfer root
#   03-deepgemm-950dt-ai-cores.patch      -> vendor/DeepGEMM-Ascend (enabled for --ai-cores 28)
#   04-build-scripts-strict-wheel-dir.patch -> DeepInfer root
#
# Never silently swallows patch failures: --apply runs a pre-flight check across
# ALL enabled patches first and aborts before modifying any file if a conflict
# is detected.
set -euo pipefail

KIT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PATCH_DIR="${KIT_DIR}/patches"

MODE="check"
REPO_DIR="${DEEPINFER_ROOT:-}"
A5_AI_CORES="${A5_AI_CORES:-32}"

PATCH_BISHENG_JIT="${PATCH_BISHENG_JIT:-1}"
PATCH_SHMEM_LLD="${PATCH_SHMEM_LLD:-1}"
PATCH_CORE_COUNT="${PATCH_CORE_COUNT:-auto}"
PATCH_BUILD_STRICT="${PATCH_BUILD_STRICT:-1}"

usage() {
  cat <<'EOF'
Usage:
  apply_patches.sh --repo <deepinfer_dir> [--check | --apply | --reverse | --status] [options]

Modes (mutually exclusive; default: --check):
  --check, --dry-run          Validate enabled patches without modifying files
  --apply                     Validate all enabled patches first, then apply + write manifest
  --reverse                   Revert applied enabled patches in reverse order
  --status                    Show applied / pending / conflict status for each patch

Options:
  --repo <dir>                Path to DeepInfer checkout (or set DEEPINFER_ROOT)
  --ai-cores <28|32>          Ascend 950DT AI core count (default: 32; 28 auto-enables patch 03)
  --enable-bisheng-jit-patch  Enable 01-deepgemm-bisheng-jit-env.patch (default: enabled)
  --disable-bisheng-jit-patch Disable 01-deepgemm-bisheng-jit-env.patch
  --enable-shmem-lld-patch    Enable 02-shmem-lld-glibc-private.patch (default: enabled)
  --disable-shmem-lld-patch   Disable 02-shmem-lld-glibc-private.patch
  --enable-core-patch         Force-enable 03-deepgemm-950dt-ai-cores.patch (even on 32 cores)
  --disable-core-patch        Force-disable 03-deepgemm-950dt-ai-cores.patch
  --enable-build-strict-patch Enable 04-build-scripts-strict-wheel-dir.patch (default: enabled)
  --disable-build-strict-patch Disable 04-build-scripts-strict-wheel-dir.patch
  -h, --help                  Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      [[ $# -ge 2 ]] || { echo "[apply_patches] ERROR: --repo requires a path" >&2; exit 2; }
      REPO_DIR="$2"
      shift 2
      ;;
    --check|--dry-run)
      MODE="check"
      shift
      ;;
    --apply)
      MODE="apply"
      shift
      ;;
    --reverse)
      MODE="reverse"
      shift
      ;;
    --status)
      MODE="status"
      shift
      ;;
    --ai-cores)
      [[ $# -ge 2 ]] || { echo "[apply_patches] ERROR: --ai-cores requires 28 or 32" >&2; exit 2; }
      A5_AI_CORES="$2"
      shift 2
      ;;
    --enable-bisheng-jit-patch) PATCH_BISHENG_JIT=1; shift ;;
    --disable-bisheng-jit-patch) PATCH_BISHENG_JIT=0; shift ;;
    --enable-shmem-lld-patch) PATCH_SHMEM_LLD=1; shift ;;
    --disable-shmem-lld-patch) PATCH_SHMEM_LLD=0; shift ;;
    --enable-core-patch) PATCH_CORE_COUNT=1; shift ;;
    --disable-core-patch) PATCH_CORE_COUNT=0; shift ;;
    --enable-build-strict-patch) PATCH_BUILD_STRICT=1; shift ;;
    --disable-build-strict-patch) PATCH_BUILD_STRICT=0; shift ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[apply_patches] ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${A5_AI_CORES}" in
  28|32) ;;
  *)
    echo "[apply_patches] ERROR: unsupported --ai-cores='${A5_AI_CORES}' (expected 28 or 32)" >&2
    exit 2
    ;;
esac

if [[ "${PATCH_CORE_COUNT}" == "auto" ]]; then
  if [[ "${A5_AI_CORES}" == "28" ]]; then
    PATCH_CORE_COUNT=1
  else
    PATCH_CORE_COUNT=0
  fi
fi

if [[ -z "${REPO_DIR}" ]]; then
  echo "[apply_patches] ERROR: --repo <deepinfer_dir> (or DEEPINFER_ROOT) is required" >&2
  exit 2
fi
if [[ ! -d "${REPO_DIR}" ]]; then
  echo "[apply_patches] ERROR: DeepInfer repo directory does not exist: ${REPO_DIR}" >&2
  exit 1
fi
REPO_DIR=$(cd "${REPO_DIR}" && pwd)

# Ordered patch table: "<id>|<patch_file>|<rel_target_dir>|<enabled>"
PATCH_SPECS=(
  "01-bisheng-jit|01-deepgemm-bisheng-jit-env.patch|vendor/DeepGEMM-Ascend|${PATCH_BISHENG_JIT}"
  "02-shmem-lld|02-shmem-lld-glibc-private.patch|.|${PATCH_SHMEM_LLD}"
  "03-ai-cores|03-deepgemm-950dt-ai-cores.patch|vendor/DeepGEMM-Ascend|${PATCH_CORE_COUNT}"
  "04-build-strict|04-build-scripts-strict-wheel-dir.patch|.|${PATCH_BUILD_STRICT}"
)

git_apply_in_dir() {
  local target_dir="$1"
  shift
  git -C "${target_dir}" apply --whitespace=nowarn "$@"
}

probe_patch_state() {
  local target_dir="$1"
  local patch_path="$2"

  if [[ ! -d "${target_dir}" ]]; then
    echo "MISSING_TARGET"
    return 0
  fi
  if [[ ! -f "${patch_path}" ]]; then
    echo "MISSING_PATCH"
    return 0
  fi

  if git_apply_in_dir "${target_dir}" --reverse --check "${patch_path}" >/dev/null 2>&1; then
    echo "APPLIED"
    return 0
  fi
  if git_apply_in_dir "${target_dir}" --check "${patch_path}" >/dev/null 2>&1; then
    echo "PENDING"
    return 0
  fi
  echo "CONFLICT"
}

echo "[apply_patches] mode=${MODE} repo=${REPO_DIR} ai_cores=${A5_AI_CORES}"
echo "[apply_patches] toggles: bisheng_jit=${PATCH_BISHENG_JIT} shmem_lld=${PATCH_SHMEM_LLD} ai_cores_patch=${PATCH_CORE_COUNT} build_strict=${PATCH_BUILD_STRICT}"

if [[ "${MODE}" == "status" ]]; then
  for spec in "${PATCH_SPECS[@]}"; do
    IFS='|' read -r pid pfile rel_target enabled <<< "${spec}"
    target_dir="${REPO_DIR}/${rel_target}"
    patch_path="${PATCH_DIR}/${pfile}"
    if [[ "${enabled}" != "1" ]]; then
      printf '  %-16s %-10s (disabled) target=%s\n' "${pid}" "SKIPPED" "${rel_target}"
      continue
    fi
    state=$(probe_patch_state "${target_dir}" "${patch_path}")
    printf '  %-16s %-14s target=%s file=%s\n' "${pid}" "${state}" "${rel_target}" "${pfile}"
  done
  exit 0
fi

if [[ "${MODE}" == "reverse" ]]; then
  manifest="${REPO_DIR}/.lake-a5-patches.manifest"
  failures=0
  for (( idx=${#PATCH_SPECS[@]}-1; idx>=0; idx-- )); do
    IFS='|' read -r pid pfile rel_target enabled <<< "${PATCH_SPECS[$idx]}"
    if [[ "${enabled}" != "1" ]]; then
      echo "  [SKIP]    ${pid} (disabled)"
      continue
    fi
    target_dir="${REPO_DIR}/${rel_target}"
    patch_path="${PATCH_DIR}/${pfile}"
    state=$(probe_patch_state "${target_dir}" "${patch_path}")
    case "${state}" in
      APPLIED)
        git_apply_in_dir "${target_dir}" --reverse "${patch_path}"
        echo "  [REVERT]  ${pid} (${rel_target})"
        ;;
      PENDING)
        echo "  [CLEAN]   ${pid} (not applied)"
        ;;
      *)
        echo "  [FAIL]    ${pid}: state=${state} target=${target_dir}" >&2
        failures=$((failures + 1))
        ;;
    esac
  done
  if [[ "${failures}" -ne 0 ]]; then
    echo "[apply_patches] ERROR: ${failures} patch(es) failed to revert" >&2
    exit 1
  fi
  rm -f "${manifest}"
  echo "[apply_patches] reverse complete"
  exit 0
fi

# Phase 1: pre-check ALL enabled patches before touching any file.
declare -a PENDING_SPECS=()
failures=0
for spec in "${PATCH_SPECS[@]}"; do
  IFS='|' read -r pid pfile rel_target enabled <<< "${spec}"
  if [[ "${enabled}" != "1" ]]; then
    echo "  [SKIP]    ${pid} (disabled)"
    continue
  fi
  target_dir="${REPO_DIR}/${rel_target}"
  patch_path="${PATCH_DIR}/${pfile}"
  state=$(probe_patch_state "${target_dir}" "${patch_path}")
  case "${state}" in
    PENDING)
      echo "  [OK]      ${pid} -> READY (${rel_target})"
      PENDING_SPECS+=("${spec}")
      ;;
    APPLIED)
      echo "  [OK]      ${pid} -> ALREADY_APPLIED (${rel_target})"
      ;;
    *)
      echo "  [FAIL]    ${pid} -> ${state} (target=${target_dir}, patch=${pfile})" >&2
      if [[ "${state}" == "CONFLICT" ]]; then
        git_apply_in_dir "${target_dir}" --check "${patch_path}" >&2 || true
      fi
      failures=$((failures + 1))
      ;;
  esac
done

if [[ "${failures}" -ne 0 ]]; then
  echo "[apply_patches] ERROR: pre-check failed for ${failures} patch(es); no files were modified" >&2
  exit 1
fi

if [[ "${MODE}" == "check" ]]; then
  echo "[apply_patches] check passed (no files modified)"
  exit 0
fi

# Phase 2: apply all pending patches and record audit manifest.
for spec in "${PENDING_SPECS[@]}"; do
  IFS='|' read -r pid pfile rel_target _ <<< "${spec}"
  target_dir="${REPO_DIR}/${rel_target}"
  patch_path="${PATCH_DIR}/${pfile}"
  git_apply_in_dir "${target_dir}" "${patch_path}"
  echo "  [APPLIED] ${pid} (${rel_target})"
done

manifest="${REPO_DIR}/.lake-a5-patches.manifest"
{
  echo "# Generated by lake a5-build/apply_patches.sh"
  echo "timestamp_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "a5_ai_cores=${A5_AI_CORES}"
  for spec in "${PATCH_SPECS[@]}"; do
    IFS='|' read -r pid pfile rel_target enabled <<< "${spec}"
    if [[ "${enabled}" == "1" ]]; then
      sha=$(sha256sum "${PATCH_DIR}/${pfile}" | awk '{print $1}')
      echo "patch=${pid} file=${pfile} target=${rel_target} sha256=${sha}"
    fi
  done
} > "${manifest}"

echo "[apply_patches] all enabled patches applied; manifest written to ${manifest}"
