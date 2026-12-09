#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Start isolated dual-pool Mooncake masters and DRAM segment holders
# (block pool + swa pool) for DeepInfer-turbo colocated role=N deployment.
#
# Defaults match the validated small_16g preset:
#   - block: master :50151, metrics :9103, 16 GiB DRAM segment
#   - swa:   master :50251, metrics :9203,  2 GiB DRAM segment
#   - metadata: P2PHANDSHAKE, protocol: tcp (override via env or CLI flags)
#
# Single-host protocol=ascend notes:
#   - Automatically defaults ASCEND_USE_SHMEM=1 and MC_ASCEND_USE_SHMEM=1
#     to avoid same-device UB-CTP self-loopback (EE1002). Set both to 0
#     explicitly for multi-host deployments if desired.
#   - Pass --host-ip auto (or HOST_IP=$(hostname -I | awk '{print $1}')) to
#     resolve a non-loopback IPv4 dynamically without hardcoding IPs.
#   - Set MOONCAKE_MASTER_LD_PRELOAD=/usr/lib64/libcrypto.so.3:/usr/lib64/libssl.so.3
#     if mooncake_master hits an OpenSSL symbol mismatch in your container.
#
# Zero hardcoded internal IPs or credentials.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

HOST_IP="${HOST_IP:-127.0.0.1}"
MOONCAKE_PROTOCOL="${MOONCAKE_PROTOCOL:-tcp}"
METADATA_SERVER="${METADATA_SERVER:-P2PHANDSHAKE}"
DEVICE_NAME="${DEVICE_NAME:-}"
RUN_DIR="${RUN_DIR:-/tmp/deepinfer-turbo-mooncake}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
MOONCAKE_MASTER_BIN="${MOONCAKE_MASTER_BIN:-mooncake_master}"
MOONCAKE_MASTER_LD_PRELOAD="${MOONCAKE_MASTER_LD_PRELOAD:-}"

ASCEND_USE_SHMEM="${ASCEND_USE_SHMEM:-}"
MC_ASCEND_USE_SHMEM="${MC_ASCEND_USE_SHMEM:-}"

BLOCK_MASTER_PORT="${BLOCK_MASTER_PORT:-50151}"
BLOCK_METRICS_PORT="${BLOCK_METRICS_PORT:-9103}"
BLOCK_STORE_PORT="${BLOCK_STORE_PORT:-18101}"
BLOCK_SEGMENT_BYTES="${BLOCK_SEGMENT_BYTES:-17179869184}"   # 16 GiB
BLOCK_LOCAL_BUFFER_BYTES="${BLOCK_LOCAL_BUFFER_BYTES:-268435456}"
BLOCK_EVICTION_HIGH_WATERMARK="${BLOCK_EVICTION_HIGH_WATERMARK:-0.90}"
BLOCK_EVICTION_RATIO="${BLOCK_EVICTION_RATIO:-0.10}"
BLOCK_LEASE_TTL_MS="${BLOCK_LEASE_TTL_MS:-10000}"

SWA_MASTER_PORT="${SWA_MASTER_PORT:-50251}"
SWA_METRICS_PORT="${SWA_METRICS_PORT:-9203}"
SWA_STORE_PORT="${SWA_STORE_PORT:-18201}"
SWA_SEGMENT_BYTES="${SWA_SEGMENT_BYTES:-2147483648}"        # 2 GiB
SWA_LOCAL_BUFFER_BYTES="${SWA_LOCAL_BUFFER_BYTES:-134217728}"
SWA_EVICTION_HIGH_WATERMARK="${SWA_EVICTION_HIGH_WATERMARK:-0.90}"
SWA_EVICTION_RATIO="${SWA_EVICTION_RATIO:-0.15}"
SWA_LEASE_TTL_MS="${SWA_LEASE_TTL_MS:-10000}"

MASTER_RPC_THREADS="${MASTER_RPC_THREADS:-16}"
MASTER_CLIENT_TTL_SEC="${MASTER_CLIENT_TTL_SEC:-60}"

START_BLOCK=1
START_SWA=1
DRY_RUN="${DRY_RUN:-0}"

usage() {
  cat <<'EOF'
Usage: start_dual_mooncake_masters.sh [OPTIONS]

Options:
  --host-ip <ip|auto>      Bind/advertise IPv4 (default: 127.0.0.1; use "auto" or non-loopback for ascend)
  --protocol <proto>       Transfer protocol: tcp | ascend | rdma (default: tcp)
  --metadata-server <uri>  Transfer Engine metadata server (default: P2PHANDSHAKE)
  --device-name <dev>      Optional RDMA/HCA device name
  --run-dir <dir>          Runtime dir for pids/logs (default: /tmp/deepinfer-turbo-mooncake)
  --block-only             Start only block master + segment holder
  --swa-only               Start only swa master + segment holder
  --dry-run                Validate isolation and print launch commands without starting
  -h, --help               Show this help

Environment variables (optional):
  ASCEND_USE_SHMEM            Single-host Ascend shmem transport (auto-set to 1 when protocol=ascend)
  MC_ASCEND_USE_SHMEM         Mooncake Ascend shmem flag (auto-set to 1 when protocol=ascend)
  MOONCAKE_MASTER_LD_PRELOAD  Optional LD_PRELOAD scoped only to mooncake_master processes
EOF
}

resolve_host_ip() {
  local cand
  cand=$(hostname -I 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i !~ /^127\./ && $i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/) {print $i; exit}}' || true)
  if [[ -z "$cand" ]]; then
    echo "[ERROR] unable to resolve a non-loopback IPv4 address via 'hostname -I'; pass --host-ip explicitly" >&2
    exit 2
  fi
  echo "$cand"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host-ip) HOST_IP="$2"; shift 2 ;;
    --protocol) MOONCAKE_PROTOCOL="$2"; shift 2 ;;
    --metadata-server) METADATA_SERVER="$2"; shift 2 ;;
    --device-name) DEVICE_NAME="$2"; shift 2 ;;
    --run-dir) RUN_DIR="$2"; shift 2 ;;
    --block-only) START_BLOCK=1; START_SWA=0; shift ;;
    --swa-only) START_BLOCK=0; START_SWA=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[ERROR] unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "$HOST_IP" == "auto" ]]; then
  HOST_IP=$(resolve_host_ip)
fi

# Validate isolation between block and swa ports.
if [[ "$BLOCK_MASTER_PORT" == "$SWA_MASTER_PORT" ]]; then
  echo "[ERROR] BLOCK_MASTER_PORT and SWA_MASTER_PORT must differ ($BLOCK_MASTER_PORT)" >&2
  exit 2
fi
if [[ "$BLOCK_METRICS_PORT" == "$SWA_METRICS_PORT" ]]; then
  echo "[ERROR] BLOCK_METRICS_PORT and SWA_METRICS_PORT must differ ($BLOCK_METRICS_PORT)" >&2
  exit 2
fi
if [[ "$BLOCK_STORE_PORT" == "$SWA_STORE_PORT" ]]; then
  echo "[ERROR] BLOCK_STORE_PORT and SWA_STORE_PORT must differ ($BLOCK_STORE_PORT)" >&2
  exit 2
fi
if [[ "$HOST_IP" == "0.0.0.0" ]]; then
  echo "[ERROR] --host-ip must be a routable address, not 0.0.0.0" >&2
  exit 2
fi
if [[ "$MOONCAKE_PROTOCOL" == "ascend" && "$HOST_IP" == 127.* ]]; then
  echo "[ERROR] protocol=ascend requires a non-loopback --host-ip (or --host-ip auto)" >&2
  exit 2
fi

if [[ "$MOONCAKE_PROTOCOL" == "ascend" ]]; then
  ASCEND_USE_SHMEM="${ASCEND_USE_SHMEM:-1}"
  MC_ASCEND_USE_SHMEM="${MC_ASCEND_USE_SHMEM:-1}"
  export ASCEND_USE_SHMEM MC_ASCEND_USE_SHMEM
elif [[ -n "$ASCEND_USE_SHMEM" || -n "$MC_ASCEND_USE_SHMEM" ]]; then
  export ASCEND_USE_SHMEM MC_ASCEND_USE_SHMEM
fi

PID_DIR="$RUN_DIR/pids"
LOG_DIR="$RUN_DIR/logs"

wait_for_port() {
  local host="$1"
  local port="$2"
  local label="$3"
  local timeout_s="${4:-20}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if "$PYTHON_BIN" -c "import socket; s=socket.create_connection(('${host}', ${port}), 0.5); s.close()" 2>/dev/null; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done
  echo "[ERROR] timed out waiting for ${label} at ${host}:${port}" >&2
  return 1
}

wait_for_file() {
  local filepath="$1"
  local label="$2"
  local timeout_s="${3:-30}"
  local elapsed=0
  while (( elapsed < timeout_s )); do
    if [[ -f "$filepath" ]]; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done
  echo "[ERROR] timed out waiting for ${label} ready file: ${filepath}" >&2
  return 1
}

launch_pool() {
  local pool="$1"
  local master_port="$2"
  local metrics_port="$3"
  local store_port="$4"
  local seg_bytes="$5"
  local local_buf_bytes="$6"
  local evict_hw="$7"
  local evict_ratio="$8"
  local lease_ttl_ms="$9"

  local master_cmd=(
    "$MOONCAKE_MASTER_BIN"
    --rpc_port="$master_port"
    --metrics_port="$metrics_port"
    --rpc_address="$HOST_IP"
    --rpc_thread_num="$MASTER_RPC_THREADS"
    --client_active_ttl_sec="$MASTER_CLIENT_TTL_SEC"
    --default_kv_lease_ttl="$lease_ttl_ms"
    --eviction_high_watermark_ratio="$evict_hw"
    --eviction_ratio="$evict_ratio"
    --enable_ha=false
    --enable_offload=false
  )
  if [[ "$METADATA_SERVER" == "P2PHANDSHAKE" ]]; then
    master_cmd+=(--enable_http_metadata_server=false)
  fi
  if [[ -n "$MOONCAKE_MASTER_LD_PRELOAD" ]]; then
    master_cmd=(env "LD_PRELOAD=${MOONCAKE_MASTER_LD_PRELOAD}" "${master_cmd[@]}")
  fi

  local ready_file="$PID_DIR/${pool}_store.ready"
  local store_cmd=(
    "$PYTHON_BIN" "$SCRIPT_DIR/store_segment_holder.py"
    --pool "$pool"
    --master "${HOST_IP}:${master_port}"
    --local-hostname "${HOST_IP}:${store_port}"
    --metadata-server "$METADATA_SERVER"
    --segment-bytes "$seg_bytes"
    --local-buffer-bytes "$local_buf_bytes"
    --protocol "$MOONCAKE_PROTOCOL"
    --ready-file "$ready_file"
  )
  if [[ -n "$DEVICE_NAME" ]]; then
    store_cmd+=(--device-name "$DEVICE_NAME")
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    if [[ "$MOONCAKE_PROTOCOL" == "ascend" ]]; then
      echo "[DRY-RUN] env: ASCEND_USE_SHMEM=${ASCEND_USE_SHMEM} MC_ASCEND_USE_SHMEM=${MC_ASCEND_USE_SHMEM}"
    fi
    echo "[DRY-RUN] ${pool}_master: ${master_cmd[*]}"
    echo "[DRY-RUN] ${pool}_store:  ${store_cmd[*]}"
    return 0
  fi

  if ! command -v "$MOONCAKE_MASTER_BIN" >/dev/null 2>&1; then
    echo "[ERROR] mooncake_master binary not found: $MOONCAKE_MASTER_BIN" >&2
    exit 1
  fi

  mkdir -p "$PID_DIR" "$LOG_DIR"
  rm -f "$ready_file"

  nohup "${master_cmd[@]}" >"$LOG_DIR/${pool}_master.log" 2>&1 &
  local master_pid=$!
  echo "$master_pid" >"$PID_DIR/${pool}_master.pid"
  echo "[INFO] started ${pool}_master (pid=${master_pid}, rpc=${HOST_IP}:${master_port}, metrics=${HOST_IP}:${metrics_port})"
  wait_for_port "$HOST_IP" "$master_port" "${pool}_master" 20

  nohup "${store_cmd[@]}" >"$LOG_DIR/${pool}_store.log" 2>&1 &
  local store_pid=$!
  echo "$store_pid" >"$PID_DIR/${pool}_store.pid"
  echo "[INFO] started ${pool}_store (pid=${store_pid}, te=${HOST_IP}:${store_port}, bytes=${seg_bytes})"
  wait_for_file "$ready_file" "${pool}_store" 30
}

if [[ "$START_BLOCK" == "1" ]]; then
  launch_pool \
    "block" "$BLOCK_MASTER_PORT" "$BLOCK_METRICS_PORT" "$BLOCK_STORE_PORT" \
    "$BLOCK_SEGMENT_BYTES" "$BLOCK_LOCAL_BUFFER_BYTES" \
    "$BLOCK_EVICTION_HIGH_WATERMARK" "$BLOCK_EVICTION_RATIO" "$BLOCK_LEASE_TTL_MS"
fi

if [[ "$START_SWA" == "1" ]]; then
  launch_pool \
    "swa" "$SWA_MASTER_PORT" "$SWA_METRICS_PORT" "$SWA_STORE_PORT" \
    "$SWA_SEGMENT_BYTES" "$SWA_LOCAL_BUFFER_BYTES" \
    "$SWA_EVICTION_HIGH_WATERMARK" "$SWA_EVICTION_RATIO" "$SWA_LEASE_TTL_MS"
fi

echo "[INFO] dual-pool Mooncake services ready (host=${HOST_IP}, protocol=${MOONCAKE_PROTOCOL}, run_dir=${RUN_DIR})"
