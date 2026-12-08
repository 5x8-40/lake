#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Stop isolated dual-pool Mooncake services cleanly (segment holders first,
# then masters) so DRAM segments unmount cleanly.
set -euo pipefail

RUN_DIR="${RUN_DIR:-/tmp/deepinfer-turbo-mooncake}"
STOP_BLOCK_STORE=1
STOP_BLOCK_MASTER=1
STOP_SWA_STORE=1
STOP_SWA_MASTER=1
FORCE=0

usage() {
  cat <<'EOF'
Usage: stop_dual_mooncake_masters.sh [OPTIONS]

Options:
  --run-dir <dir>       Runtime dir used by start_dual_mooncake_masters.sh
  --block-only          Stop only block segment holder + master
  --swa-only            Stop only swa segment holder + master
  --only-block-master   Stop only block master (fault-injection testing)
  --only-swa-master     Stop only swa master (fault-injection testing)
  --force               Send SIGKILL immediately
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --run-dir) RUN_DIR="$2"; shift 2 ;;
    --block-only) STOP_SWA_STORE=0; STOP_SWA_MASTER=0; shift ;;
    --swa-only) STOP_BLOCK_STORE=0; STOP_BLOCK_MASTER=0; shift ;;
    --only-block-master)
      STOP_BLOCK_STORE=0; STOP_SWA_STORE=0; STOP_SWA_MASTER=0; STOP_BLOCK_MASTER=1; shift ;;
    --only-swa-master)
      STOP_BLOCK_STORE=0; STOP_BLOCK_MASTER=0; STOP_SWA_STORE=0; STOP_SWA_MASTER=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[ERROR] unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

PID_DIR="$RUN_DIR/pids"

stop_pidfile() {
  local label="$1"
  local pidfile="$2"
  local force="$3"

  if [[ ! -f "$pidfile" ]]; then
    echo "[INFO] ${label}: no pidfile (${pidfile})"
    return 0
  fi
  local pid
  pid=$(cat "$pidfile" 2>/dev/null || true)
  if [[ -z "$pid" ]] || ! kill -0 "$pid" 2>/dev/null; then
    echo "[INFO] ${label}: already stopped (pid=${pid:-none})"
    rm -f "$pidfile"
    return 0
  fi

  local sig="TERM"
  if [[ "$force" == "1" ]]; then
    sig="KILL"
  fi
  kill "-${sig}" "$pid" 2>/dev/null || true

  local waited=0
  while kill -0 "$pid" 2>/dev/null && (( waited < 10 )); do
    sleep 1
    waited=$((waited + 1))
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "[WARN] ${label} (pid=${pid}) did not exit on SIG${sig}, sending SIGKILL"
    kill -KILL "$pid" 2>/dev/null || true
  fi
  rm -f "$pidfile" "$PID_DIR/${label}.ready"
  echo "[INFO] stopped ${label} (pid=${pid})"
}

if [[ "$STOP_BLOCK_STORE" == "1" ]]; then
  stop_pidfile "block_store" "$PID_DIR/block_store.pid" "$FORCE"
fi
if [[ "$STOP_SWA_STORE" == "1" ]]; then
  stop_pidfile "swa_store" "$PID_DIR/swa_store.pid" "$FORCE"
fi
if [[ "$STOP_BLOCK_MASTER" == "1" ]]; then
  stop_pidfile "block_master" "$PID_DIR/block_master.pid" "$FORCE"
fi
if [[ "$STOP_SWA_MASTER" == "1" ]]; then
  stop_pidfile "swa_master" "$PID_DIR/swa_master.pid" "$FORCE"
fi

echo "[INFO] stop_dual_mooncake_masters completed"
