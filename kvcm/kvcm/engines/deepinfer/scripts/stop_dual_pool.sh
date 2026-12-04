#!/usr/bin/env bash
# Stop DeepInfer dual-pool Mooncake services cleanly (Store Services first, then Masters).
#
# Usage:
#   bash stop_dual_pool.sh [--run-dir <dir>] [--block-only | --swa-only]
#                          [--only-block-master | --only-swa-master]
#                          [--keep-masters] [--force]
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"

STOP_BLOCK_STORE=1
STOP_BLOCK_MASTER=1
STOP_SWA_STORE=1
STOP_SWA_MASTER=1
FORCE=0

usage() {
  cat <<'EOF'
Usage: stop_dual_pool.sh [OPTIONS]

Options:
  --run-dir <dir>       Runtime dir used by start_dual_pool.sh (default: /tmp/deepinfer-mooncake)
  --block-only          Stop only block Store Service + Master
  --swa-only            Stop only SWA Store Service + Master
  --only-block-master   Stop only block Master (useful for fault-injection tests)
  --only-swa-master     Stop only SWA Master (useful for fault-injection tests)
  --keep-masters        Stop Store Services only, keep Masters running
  --force               Send SIGKILL immediately
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --run-dir)
      RUN_DIR="$2"
      LOG_DIR="$RUN_DIR/logs"
      PID_DIR="$RUN_DIR/pids"
      CONF_DIR="$RUN_DIR/conf"
      shift 2
      ;;
    --block-only)
      STOP_SWA_STORE=0
      STOP_SWA_MASTER=0
      shift
      ;;
    --swa-only)
      STOP_BLOCK_STORE=0
      STOP_BLOCK_MASTER=0
      shift
      ;;
    --only-block-master)
      STOP_BLOCK_STORE=0
      STOP_SWA_STORE=0
      STOP_SWA_MASTER=0
      STOP_BLOCK_MASTER=1
      shift
      ;;
    --only-swa-master)
      STOP_BLOCK_STORE=0
      STOP_BLOCK_MASTER=0
      STOP_SWA_STORE=0
      STOP_SWA_MASTER=1
      shift
      ;;
    --keep-masters)
      STOP_BLOCK_MASTER=0
      STOP_SWA_MASTER=0
      shift
      ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) log_err "unknown argument: $1"; usage >&2; exit 2 ;;
  esac
done

# 1. 先停 Store Service，确保 segment 优雅 unmount。
if [[ "$STOP_BLOCK_STORE" == "1" ]]; then
  stop_pidfile "block_store" "$PID_DIR/block_store.pid" "$FORCE"
fi
if [[ "$STOP_SWA_STORE" == "1" ]]; then
  stop_pidfile "swa_store" "$PID_DIR/swa_store.pid" "$FORCE"
fi

# 2. 再停 Master。
if [[ "$STOP_BLOCK_MASTER" == "1" ]]; then
  stop_pidfile "block_master" "$PID_DIR/block_master.pid" "$FORCE"
fi
if [[ "$STOP_SWA_MASTER" == "1" ]]; then
  stop_pidfile "swa_master" "$PID_DIR/swa_master.pid" "$FORCE"
fi

log_info "stop_dual_pool completed"
