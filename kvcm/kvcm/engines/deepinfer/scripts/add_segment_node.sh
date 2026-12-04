#!/usr/bin/env bash
# Register an additional DRAM segment node into an existing DeepInfer block OR SWA pool.
#
# Target data plane: RDMA/DMA (RoCE / IB: --protocol rdma; Ascend A2/A5 HIXL: --protocol ascend).
# TCP (--protocol tcp) is retained only as a smoke / no-RDMA fallback baseline.
# Note: to scale out NoF SSD capacity on the block pool, register additional SPDK NVMe-oF
# targets onto block Master via `python3 -m mooncake.mooncake_ssd_register` (MountNoFSegment).
#
# Multi-node scale-out example (add a 32 GiB DRAM node to the block pool over RDMA):
#   bash add_segment_node.sh \
#     --pool block \
#     --master 10.0.0.1:50151 \
#     --admin-url http://10.0.0.1:9103 \
#     --segment-bytes 34359738368 \
#     --host-ip 10.0.0.2 \
#     --te-port 18102 \
#     --protocol rdma \
#     --device-name mlx5_0
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/common.sh"

POOL=""
MASTER_ADDR=""
ADMIN_URL=""
METADATA_SERVER="P2PHANDSHAKE"
SEGMENT_BYTES=""
LOCAL_BUFFER_BYTES=$((128 * 1024 * 1024))
PROTOCOL="rdma"
DEVICE_NAME=""
NODE_HOST_IP=""
TE_PORT=""
NODE_ID=""
ASCEND_DEVICE=""
ASCEND_BASE_PORT=""
HCCL_PORT_RANGE=""
DRY_RUN=0
DO_STOP=0

usage() {
  cat <<'EOF'
Usage: add_segment_node.sh --pool <block|swa> --master <host:port> --segment-bytes <bytes> --te-port <port> [OPTIONS]

Required (for start):
  --pool <block|swa>         Target pool to expand
  --master <host:port>       Target pool Master RPC address
  --segment-bytes <bytes>    DRAM capacity to mount from this node (positive integer)
  --te-port <port>           Local Transfer Engine listen port on this node

Options:
  --host-ip <ip>             Local IPv4 advertised to Master (auto-detected if omitted)
  --metadata-server <uri>    Transfer Engine metadata server (default: P2PHANDSHAKE; must match target pool only)
  --admin-url <url>          Optional Master admin URL (e.g. http://master:9103) to verify mount
  --local-buffer-bytes <n>   Transfer Engine local buffer bytes (default: 134217728)
  --protocol <proto>         rdma | ascend | tcp (default: rdma; tcp is smoke/fallback only)
  --device-name <dev>        RDMA/HCA device name(s)
  --node-id <id>             Unique tag for pid/log filenames (default: <pool>_seg_<te-port>)
  --ascend-device <id>       Physical NPU id (protocol=ascend)
  --ascend-base-port <port>  ASCEND_BASE_PORT (protocol=ascend)
  --hccl-port-range <range>  HCCL_NPU_SOCKET_PORT_RANGE (protocol=ascend)
  --run-dir <dir>            Runtime dir for pids/logs (default: /tmp/deepinfer-mooncake)
  --stop                     Stop the previously started extra segment node identified by --node-id/--pool+--te-port
  --dry-run                  Validate parameters and print command without launching
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pool) POOL="$2"; shift 2 ;;
    --master) MASTER_ADDR="$2"; shift 2 ;;
    --admin-url) ADMIN_URL="$2"; shift 2 ;;
    --metadata-server) METADATA_SERVER="$2"; shift 2 ;;
    --segment-bytes) SEGMENT_BYTES="$2"; shift 2 ;;
    --local-buffer-bytes) LOCAL_BUFFER_BYTES="$2"; shift 2 ;;
    --protocol) PROTOCOL="$2"; shift 2 ;;
    --device-name) DEVICE_NAME="$2"; shift 2 ;;
    --host-ip) NODE_HOST_IP="$2"; shift 2 ;;
    --te-port) TE_PORT="$2"; shift 2 ;;
    --node-id) NODE_ID="$2"; shift 2 ;;
    --ascend-device) ASCEND_DEVICE="$2"; shift 2 ;;
    --ascend-base-port) ASCEND_BASE_PORT="$2"; shift 2 ;;
    --hccl-port-range) HCCL_PORT_RANGE="$2"; shift 2 ;;
    --run-dir)
      RUN_DIR="$2"
      LOG_DIR="$RUN_DIR/logs"
      PID_DIR="$RUN_DIR/pids"
      shift 2
      ;;
    --stop) DO_STOP=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) log_err "unknown argument: $1"; usage >&2; exit 2 ;;
  esac
done

if [[ "$POOL" != "block" && "$POOL" != "swa" ]]; then
  log_err "--pool must be 'block' or 'swa'"
  exit 2
fi

if [[ -z "$NODE_ID" ]]; then
  if [[ -z "$TE_PORT" ]]; then
    log_err "specify --te-port or --node-id"
    exit 2
  fi
  NODE_ID="${POOL}_seg_${TE_PORT}"
fi

PIDFILE="$PID_DIR/${NODE_ID}.pid"
LOGFILE="$LOG_DIR/${NODE_ID}.log"
READYFILE="$RUN_DIR/${NODE_ID}.ready"

if [[ "$DO_STOP" == "1" ]]; then
  stop_pidfile "$NODE_ID" "$PIDFILE" 0
  exit 0
fi

if [[ -z "$MASTER_ADDR" || -z "$SEGMENT_BYTES" || -z "$TE_PORT" ]]; then
  log_err "--master, --segment-bytes, and --te-port are required"
  usage >&2
  exit 2
fi
if [[ ! "$SEGMENT_BYTES" =~ ^[0-9]+$ ]] || (( SEGMENT_BYTES <= 0 )); then
  log_err "--segment-bytes must be a positive integer"
  exit 2
fi
if [[ ! "$TE_PORT" =~ ^[0-9]+$ ]] || (( TE_PORT < 1 || TE_PORT > 65535 )); then
  log_err "--te-port must be in 1..65535"
  exit 2
fi

if [[ -n "$NODE_HOST_IP" ]]; then
  HOST_IP="$NODE_HOST_IP"
else
  HOST_IP=$(detect_host_ip "$PROTOCOL")
fi
if [[ "$PROTOCOL" == "ascend" && "$HOST_IP" == 127.* ]]; then
  log_err "protocol=ascend requires a non-loopback --host-ip"
  exit 2
fi

LOCAL_EP="${HOST_IP}:${TE_PORT}"

CMD=(
  "$PYTHON_BIN" "$SCRIPT_DIR/store_segment_holder.py"
  --pool "$POOL"
  --master "$MASTER_ADDR"
  --local-hostname "$LOCAL_EP"
  --metadata-server "$METADATA_SERVER"
  --segment-bytes "$SEGMENT_BYTES"
  --local-buffer-bytes "$LOCAL_BUFFER_BYTES"
  --protocol "$PROTOCOL"
  --device-name "$DEVICE_NAME"
  --ready-file "$READYFILE"
)
if [[ "$PROTOCOL" == "ascend" ]]; then
  [[ -n "$ASCEND_DEVICE" ]] && CMD+=(--ascend-device "$ASCEND_DEVICE")
  [[ -n "$ASCEND_BASE_PORT" ]] && CMD+=(--ascend-base-port "$ASCEND_BASE_PORT")
  [[ -n "$HCCL_PORT_RANGE" ]] && CMD+=(--hccl-port-range "$HCCL_PORT_RANGE")
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log_info "[dry-run] extra segment ($NODE_ID -> pool=$POOL master=$MASTER_ADDR): $(printf '%q ' "${CMD[@]}")"
  exit 0
fi

ensure_runtime_dirs
setup_mooncake_ld_path

if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  log_info "$NODE_ID already running (pid=$(cat "$PIDFILE"))"
  exit 0
fi

rm -f "$READYFILE"
log_info "registering extra DRAM segment $LOCAL_EP (${SEGMENT_BYTES}B) into pool=$POOL master=$MASTER_ADDR"
nohup "${CMD[@]}" >>"$LOGFILE" 2>&1 &
echo $! >"$PIDFILE"

if [[ -n "$ADMIN_URL" ]]; then
  wait_for_segment_registered "$POOL" "$ADMIN_URL" "$LOCAL_EP" "" 60
  log_info "$NODE_ID READY (pid=$(cat "$PIDFILE"), verified on $ADMIN_URL)"
else
  for _ in $(seq 1 60); do
    [[ -f "$READYFILE" ]] && break
    sleep 0.5
  done
  if [[ ! -f "$READYFILE" ]]; then
    log_err "$NODE_ID did not write readyfile within 30s (see $LOGFILE)"
    exit 1
  fi
  log_info "$NODE_ID READY (pid=$(cat "$PIDFILE"), log=$LOGFILE)"
fi
