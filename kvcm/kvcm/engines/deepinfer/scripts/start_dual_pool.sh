#!/usr/bin/env bash
# Start isolated dual-pool Mooncake services (block pool + SWA pool) for DeepInfer.
#
# Target data plane: RDMA/DMA (RoCE / IB: --protocol rdma; Ascend A2/A5 HIXL: --protocol ascend).
# TCP (--protocol tcp) is retained only as a local smoke / no-RDMA fallback baseline.
#
# Usage:
#   bash start_dual_pool.sh [--preset smoke|small-16g|small-64g|block-nof-ssd] \
#       [--protocol rdma|ascend|tcp] [--host-ip <ip>] \
#       [--metadata-mode p2p|http|etcd|redis] \
#       [--block-metadata-server <uri> --swa-metadata-server <uri>] \
#       [--block-segment-type dram|nof_ssd] [--block-nof-targets <spdk_list>] \
#       [--block-worker-segment-bytes <bytes>] [--swa-worker-segment-bytes <bytes>] \
#       [--store-mode python|service] [--block-only | --swa-only] [--dry-run]
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/common.sh"

PRESET="${PRESET:-smoke}"
DRY_RUN="${DRY_RUN:-0}"
START_BLOCK=1
START_SWA=1
STORE_SERVICE_MODE="${STORE_SERVICE_MODE:-python}"
CLI_PROTOCOL=""
CLI_HOST_IP=""
CLI_METADATA_MODE=""
CLI_BLOCK_METADATA_SERVER=""
CLI_SWA_METADATA_SERVER=""
CLI_DEVICE_NAME=""
CLI_BLOCK_SEGMENT_TYPE=""
CLI_BLOCK_NOF_TARGETS=""
CLI_BLOCK_WORKER_SEG=""
CLI_SWA_WORKER_SEG=""

usage() {
  cat <<'EOF'
Usage: start_dual_pool.sh [OPTIONS]

Options:
  --preset <name|path>              smoke (1GiB/1GiB DRAM) | small-16g (16GiB/2GiB DRAM) |
                                    small-64g (64GiB/4GiB DRAM) | block-nof-ssd (block NoF SSD + SWA 2GiB DRAM) | env file
  --protocol <proto>                rdma | ascend | tcp (target data plane is rdma/ascend; tcp is smoke/fallback only)
  --device-name <dev>               RDMA/HCA device name (optional)
  --host-ip <ip>                    Bind/advertise IPv4 (default: 127.0.0.1 for tcp, auto non-loopback for rdma/ascend)
  --metadata-mode <mode>            p2p (P2PHANDSHAKE) | http (per-pool embedded or external HTTP) | etcd | redis
  --block-metadata-server <uri>     Explicit metadata server URI for block pool (required for etcd/redis)
  --swa-metadata-server <uri>       Explicit metadata server URI for SWA pool (required for etcd/redis; must differ from block)
  --block-segment-type <type>       dram | nof_ssd (override preset block pool storage media; SWA always stays dram)
  --block-nof-targets <spdk_list>   SPDK NVMe-oF target list passed to `python3 -m mooncake.mooncake_ssd_register`
                                    (e.g. "ip:10.0.0.21 path:/home/spdk;ip:10.0.0.22 path:/home/spdk")
  --block-worker-segment-bytes <n>  Worker global_segment_size for block pool (bytes >= 0, default: 0 pure client)
  --swa-worker-segment-bytes <n>    Worker global_segment_size for SWA pool (bytes >= 0, default: 0 pure client)
  --store-mode <mode>               python (store_segment_holder.py, default) | service (mooncake.mooncake_store_service)
  --run-dir <dir>                   Runtime dir for pids/logs/conf (default: /tmp/deepinfer-mooncake)
  --block-only                      Start only block pool (Master + Store Service / NoF registration)
  --swa-only                        Start only SWA pool (Master + Store Service)
  --dry-run                         Validate isolation and print commands without launching
  -h, --help                        Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --preset) PRESET="$2"; shift 2 ;;
    --protocol) CLI_PROTOCOL="$2"; shift 2 ;;
    --device-name) CLI_DEVICE_NAME="$2"; shift 2 ;;
    --host-ip) CLI_HOST_IP="$2"; shift 2 ;;
    --metadata-mode) CLI_METADATA_MODE="$2"; shift 2 ;;
    --block-metadata-server) CLI_BLOCK_METADATA_SERVER="$2"; shift 2 ;;
    --swa-metadata-server) CLI_SWA_METADATA_SERVER="$2"; shift 2 ;;
    --block-segment-type) CLI_BLOCK_SEGMENT_TYPE="$2"; shift 2 ;;
    --block-nof-targets) CLI_BLOCK_NOF_TARGETS="$2"; shift 2 ;;
    --block-worker-segment-bytes) CLI_BLOCK_WORKER_SEG="$2"; shift 2 ;;
    --swa-worker-segment-bytes) CLI_SWA_WORKER_SEG="$2"; shift 2 ;;
    --store-mode) STORE_SERVICE_MODE="$2"; shift 2 ;;
    --run-dir)
      RUN_DIR="$2"
      LOG_DIR="$RUN_DIR/logs"
      PID_DIR="$RUN_DIR/pids"
      CONF_DIR="$RUN_DIR/conf"
      shift 2
      ;;
    --block-only) START_BLOCK=1; START_SWA=0; shift ;;
    --swa-only) START_BLOCK=0; START_SWA=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) log_err "unknown argument: $1"; usage >&2; exit 2 ;;
  esac
done

load_preset "$PRESET"

if [[ -n "$CLI_PROTOCOL" ]]; then PROTOCOL="$CLI_PROTOCOL"; fi
if [[ -n "$CLI_DEVICE_NAME" ]]; then DEVICE_NAME="$CLI_DEVICE_NAME"; fi
if [[ -n "$CLI_METADATA_MODE" ]]; then METADATA_MODE="$CLI_METADATA_MODE"; fi
if [[ -n "$CLI_HOST_IP" ]]; then HOST_IP="$CLI_HOST_IP"; fi
if [[ -n "$CLI_BLOCK_SEGMENT_TYPE" ]]; then
  BLOCK_SEGMENT_TYPE="$CLI_BLOCK_SEGMENT_TYPE"
  if [[ "$BLOCK_SEGMENT_TYPE" == "nof_ssd" ]]; then
    BLOCK_REPLICA_NUM="${BLOCK_REPLICA_NUM_OVERRIDE:-0}"
    BLOCK_NOF_REPLICA_NUM="${BLOCK_NOF_REPLICA_NUM_OVERRIDE:-1}"
    if [[ "${BLOCK_SEGMENT_BYTES_OVERRIDE:-}" != "" ]]; then
      BLOCK_SEGMENT_BYTES="$BLOCK_SEGMENT_BYTES_OVERRIDE"
    else
      BLOCK_SEGMENT_BYTES=0
    fi
  else
    BLOCK_REPLICA_NUM="${BLOCK_REPLICA_NUM_OVERRIDE:-1}"
    BLOCK_NOF_REPLICA_NUM="${BLOCK_NOF_REPLICA_NUM_OVERRIDE:-0}"
  fi
fi
if [[ -n "$CLI_BLOCK_NOF_TARGETS" ]]; then BLOCK_NOF_SPDK_TARGETS="$CLI_BLOCK_NOF_TARGETS"; fi
if [[ -n "$CLI_BLOCK_WORKER_SEG" ]]; then BLOCK_WORKER_GLOBAL_SEGMENT_SIZE="$CLI_BLOCK_WORKER_SEG"; fi
if [[ -n "$CLI_SWA_WORKER_SEG" ]]; then SWA_WORKER_GLOBAL_SEGMENT_SIZE="$CLI_SWA_WORKER_SEG"; fi

BLOCK_SEGMENT_TYPE="${BLOCK_SEGMENT_TYPE:-dram}"
SWA_SEGMENT_TYPE="${SWA_SEGMENT_TYPE:-dram}"
BLOCK_REPLICA_NUM="${BLOCK_REPLICA_NUM:-1}"
BLOCK_NOF_REPLICA_NUM="${BLOCK_NOF_REPLICA_NUM:-0}"
SWA_REPLICA_NUM="${SWA_REPLICA_NUM:-1}"
SWA_NOF_REPLICA_NUM="${SWA_NOF_REPLICA_NUM:-0}"
BLOCK_WORKER_GLOBAL_SEGMENT_SIZE="${BLOCK_WORKER_GLOBAL_SEGMENT_SIZE:-0}"
SWA_WORKER_GLOBAL_SEGMENT_SIZE="${SWA_WORKER_GLOBAL_SEGMENT_SIZE:-0}"
BLOCK_NOF_SPDK_TARGETS="${BLOCK_NOF_SPDK_TARGETS:-}"
BLOCK_NOF_EVICTION_HIGH_WATERMARK="${BLOCK_NOF_EVICTION_HIGH_WATERMARK:-0.90}"
BLOCK_NOF_EVICTION_RATIO="${BLOCK_NOF_EVICTION_RATIO:-0.05}"
BLOCK_NOF_HEARTBEAT_INTERVAL_SEC="${BLOCK_NOF_HEARTBEAT_INTERVAL_SEC:-10}"
BLOCK_NOF_HEARTBEAT_PROBE_TIMEOUT_MS="${BLOCK_NOF_HEARTBEAT_PROBE_TIMEOUT_MS:-1000}"
BLOCK_NOF_HEARTBEAT_FAILURES_THRESHOLD="${BLOCK_NOF_HEARTBEAT_FAILURES_THRESHOLD:-3}"

if [[ "$METADATA_MODE" != "p2p" && "$METADATA_MODE" != "http" && "$METADATA_MODE" != "etcd" && "$METADATA_MODE" != "redis" ]]; then
  log_err "invalid --metadata-mode '$METADATA_MODE' (expected: p2p | http | etcd | redis)"
  exit 2
fi
if [[ "$STORE_SERVICE_MODE" != "python" && "$STORE_SERVICE_MODE" != "service" ]]; then
  log_err "invalid --store-mode '$STORE_SERVICE_MODE' (expected: python | service)"
  exit 2
fi

HOST_IP=$(detect_host_ip "$PROTOCOL")
if [[ "$HOST_IP" == "0.0.0.0" ]]; then
  log_err "--host-ip must be a routable/advertisable IPv4 address, not 0.0.0.0"
  exit 2
fi
if [[ "$PROTOCOL" == "ascend" && "$HOST_IP" == 127.* ]]; then
  log_err "protocol=ascend requires a non-loopback --host-ip (AdxlEngine rejects localhost/127.0.0.1)"
  exit 2
fi

validate_dual_pool_isolation

BLOCK_MASTER_ADDR="${HOST_IP}:${BLOCK_MASTER_RPC_PORT}"
SWA_MASTER_ADDR="${HOST_IP}:${SWA_MASTER_RPC_PORT}"
BLOCK_ADMIN_URL="http://${HOST_IP}:${BLOCK_MASTER_METRICS_PORT}"
SWA_ADMIN_URL="http://${HOST_IP}:${SWA_MASTER_METRICS_PORT}"

EMBEDDED_HTTP_META=0
case "$METADATA_MODE" in
  p2p)
    BLOCK_METADATA_SERVER="P2PHANDSHAKE"
    SWA_METADATA_SERVER="P2PHANDSHAKE"
    ;;
  http)
    if [[ -n "$CLI_BLOCK_METADATA_SERVER" || -n "$CLI_SWA_METADATA_SERVER" ]]; then
      BLOCK_METADATA_SERVER="$CLI_BLOCK_METADATA_SERVER"
      SWA_METADATA_SERVER="$CLI_SWA_METADATA_SERVER"
    else
      EMBEDDED_HTTP_META=1
      BLOCK_METADATA_SERVER="http://${HOST_IP}:${BLOCK_METADATA_HTTP_PORT}/metadata"
      SWA_METADATA_SERVER="http://${HOST_IP}:${SWA_METADATA_HTTP_PORT}/metadata"
    fi
    ;;
  etcd|redis)
    BLOCK_METADATA_SERVER="$CLI_BLOCK_METADATA_SERVER"
    SWA_METADATA_SERVER="$CLI_SWA_METADATA_SERVER"
    ;;
esac

validate_metadata_server_isolation "$METADATA_MODE" "$BLOCK_METADATA_SERVER" "$SWA_METADATA_SERVER"

BLOCK_STORE_EP="${HOST_IP}:${BLOCK_STORE_TE_PORT}"
SWA_STORE_EP="${HOST_IP}:${SWA_STORE_TE_PORT}"

log_info "preset=$PRESET_NAME protocol=$PROTOCOL host_ip=$HOST_IP metadata=$METADATA_MODE store_mode=$STORE_SERVICE_MODE"
log_info "  block: media=$BLOCK_SEGMENT_TYPE replica=(mem=$BLOCK_REPLICA_NUM,nof=$BLOCK_NOF_REPLICA_NUM) master=$BLOCK_MASTER_ADDR admin=$BLOCK_ADMIN_URL meta=$BLOCK_METADATA_SERVER seg=$BLOCK_STORE_EP (${BLOCK_SEGMENT_BYTES}B) worker_seg=${BLOCK_WORKER_GLOBAL_SEGMENT_SIZE}B"
log_info "  swa  : media=$SWA_SEGMENT_TYPE replica=(mem=$SWA_REPLICA_NUM,nof=$SWA_NOF_REPLICA_NUM) master=$SWA_MASTER_ADDR admin=$SWA_ADMIN_URL meta=$SWA_METADATA_SERVER seg=$SWA_STORE_EP (${SWA_SEGMENT_BYTES}B) worker_seg=${SWA_WORKER_GLOBAL_SEGMENT_SIZE}B"

if [[ "$DRY_RUN" != "1" ]]; then
  ensure_runtime_dirs
  setup_mooncake_ld_path
  if ! command -v "$MC_MASTER_BIN" >/dev/null 2>&1; then
    log_err "cannot find '$MC_MASTER_BIN' in PATH (install mooncake or set MC_MASTER_BIN)"
    exit 1
  fi
fi

build_master_cmd() {
  local pool="$1" rpc_port="$2" metrics_port="$3" meta_port="$4" hw="$5" ratio="$6" lease_ms="$7" seg_type="$8"
  local port_flag="--rpc_port"
  if [[ "$DRY_RUN" != "1" ]]; then
    port_flag=$(master_port_flag)
  fi
  local cmd=(
    "$MC_MASTER_BIN"
    "$port_flag" "$rpc_port"
    "--metrics_port" "$metrics_port"
    "--eviction_high_watermark_ratio" "$hw"
    "--eviction_ratio" "$ratio"
    "--default_kv_lease_ttl" "$lease_ms"
    "--enable_offload=false"
    "--client_ttl=${MASTER_CLIENT_TTL_SEC}"
    "--rpc_thread_num=${MASTER_RPC_THREADS}"
  )
  if [[ "$DRY_RUN" == "1" ]] || master_supports_flag "--enable_ha"; then
    cmd+=("--enable_ha=false")
  fi
  if [[ "$EMBEDDED_HTTP_META" == "1" ]]; then
    cmd+=(
      "--enable_http_metadata_server=true"
      "--http_metadata_server_host=${HOST_IP}"
      "--http_metadata_server_port=${meta_port}"
    )
  fi
  if [[ "$pool" == "block" && "$seg_type" == "nof_ssd" ]]; then
    if [[ "$DRY_RUN" == "1" ]] || master_supports_flag "--nof_eviction_high_watermark_ratio"; then
      cmd+=(
        "--nof_eviction_high_watermark_ratio=${BLOCK_NOF_EVICTION_HIGH_WATERMARK}"
        "--nof_eviction_ratio=${BLOCK_NOF_EVICTION_RATIO}"
        "--nof_heartbeat_interval_sec=${BLOCK_NOF_HEARTBEAT_INTERVAL_SEC}"
        "--nof_heartbeat_probe_timeout_ms=${BLOCK_NOF_HEARTBEAT_PROBE_TIMEOUT_MS}"
        "--nof_heartbeat_failures_threshold=${BLOCK_NOF_HEARTBEAT_FAILURES_THRESHOLD}"
      )
    else
      log_err "warning: $MC_MASTER_BIN does not expose --nof_* flags; ensure Mooncake was compiled with -DUSE_NOF=ON"
    fi
  fi
  printf '%q ' "${cmd[@]}"
  printf '\n'
}

start_master() {
  local pool="$1" rpc_port="$2" metrics_port="$3" meta_port="$4" hw="$5" ratio="$6" lease_ms="$7" seg_type="$8"
  local pidfile="$PID_DIR/${pool}_master.pid"
  local logfile="$LOG_DIR/${pool}_master.log"
  local cmd_str
  cmd_str=$(build_master_cmd "$pool" "$rpc_port" "$metrics_port" "$meta_port" "$hw" "$ratio" "$lease_ms" "$seg_type")

  if [[ "$DRY_RUN" == "1" ]]; then
    log_info "[dry-run] ${pool}_master: $cmd_str"
    return 0
  fi

  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    log_info "${pool}_master already running (pid=$(cat "$pidfile"))"
    return 0
  fi

  log_info "starting ${pool}_master on ${HOST_IP}:${rpc_port} (metrics :${metrics_port}, media=${seg_type})"
  nohup bash -c "exec $cmd_str" >>"$logfile" 2>&1 &
  echo $! >"$pidfile"
  wait_for_port "${pool}_master" "$HOST_IP" "$rpc_port" 30
  if [[ "$EMBEDDED_HTTP_META" == "1" ]]; then
    wait_for_port "${pool}_metadata_http" "$HOST_IP" "$meta_port" 30
  fi
  log_info "${pool}_master UP (pid=$(cat "$pidfile"), log=$logfile)"
}

render_store_json() {
  local out_file="$1" local_ep="$2" master_addr="$3" meta_srv="$4" seg_bytes="$5" buf_bytes="$6"
  cat >"$out_file" <<EOF
{
  "local_hostname": "${local_ep}",
  "metadata_server": "${meta_srv}",
  "global_segment_size": ${seg_bytes},
  "local_buffer_size": ${buf_bytes},
  "protocol": "${PROTOCOL}",
  "device_name": "${DEVICE_NAME}",
  "master_server_address": "${master_addr}",
  "tenant_id": "default",
  "enable_ssd_offload": false,
  "enable_client_http_server": false
}
EOF
}

start_store_service() {
  local pool="$1" local_ep="$2" master_addr="$3" meta_srv="$4" seg_bytes="$5" buf_bytes="$6" \
        http_port="$7" ascend_dev="$8" ascend_base_port="$9" hccl_range="${10}" \
        admin_url="${11}" other_admin_url="${12}"
  local pidfile="$PID_DIR/${pool}_store.pid"
  local logfile="$LOG_DIR/${pool}_store.log"
  local readyfile="$RUN_DIR/${pool}_store.ready"
  local conf_file="$CONF_DIR/${pool}_store_service.json"

  local cmd=()
  if [[ "$STORE_SERVICE_MODE" == "service" ]]; then
    cmd=(
      "$PYTHON_BIN" -m mooncake.mooncake_store_service
      --config "$conf_file"
      --port "$http_port"
    )
  else
    cmd=(
      "$PYTHON_BIN" "$SCRIPT_DIR/store_segment_holder.py"
      --pool "$pool"
      --master "$master_addr"
      --local-hostname "$local_ep"
      --metadata-server "$meta_srv"
      --segment-bytes "$seg_bytes"
      --local-buffer-bytes "$buf_bytes"
      --protocol "$PROTOCOL"
      --device-name "$DEVICE_NAME"
      --ready-file "$readyfile"
    )
    if [[ "$PROTOCOL" == "ascend" ]]; then
      cmd+=(
        --ascend-device "$ascend_dev"
        --ascend-base-port "$ascend_base_port"
        --hccl-port-range "$hccl_range"
      )
    fi
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    log_info "[dry-run] ${pool}_store: $(printf '%q ' "${cmd[@]}")"
    return 0
  fi

  render_store_json "$conf_file" "$local_ep" "$master_addr" "$meta_srv" "$seg_bytes" "$buf_bytes"

  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    log_info "${pool}_store already running (pid=$(cat "$pidfile"))"
    return 0
  fi

  rm -f "$readyfile"
  log_info "starting ${pool}_store (${local_ep} -> ${master_addr}, ${seg_bytes}B)"
  if [[ "$STORE_SERVICE_MODE" == "service" && "$PROTOCOL" == "ascend" ]]; then
    ASCEND_RT_VISIBLE_DEVICES="$ascend_dev" \
    ASCEND_BASE_PORT="$ascend_base_port" \
    HCCL_NPU_SOCKET_PORT_RANGE="$hccl_range" \
    nohup "${cmd[@]}" >>"$logfile" 2>&1 &
  else
    nohup "${cmd[@]}" >>"$logfile" 2>&1 &
  fi
  echo $! >"$pidfile"

  wait_for_segment_registered "$pool" "$admin_url" "$local_ep" "$other_admin_url" 60
  log_info "${pool}_store READY (pid=$(cat "$pidfile"), seg=$local_ep verified on $admin_url)"
}

register_block_nof_segments() {
  local master_addr="$1" spdk_targets="$2"
  if [[ -z "$spdk_targets" ]]; then
    log_info "block pool is in NoF SSD mode (BLOCK_SEGMENT_TYPE=nof_ssd, BLOCK_NOF_SPDK_TARGETS not set)."
    log_info "  Mount NoF SSD segments onto block Master (${master_addr}) via MasterService::MountNoFSegment:"
    log_info "    ${PYTHON_BIN} -m mooncake.mooncake_ssd_register --master_server_address ${master_addr} --spdk_list \"ip:<spdk_host> path:<spdk_dir>\""
    log_info "  Ensure Mooncake is built with -DUSE_NOF=ON and workers export MC_STORE_REGISTER_SPDK=1 + hugepages."
    return 0
  fi

  local cmd=(
    "$PYTHON_BIN" -m mooncake.mooncake_ssd_register
    --master_server_address "$master_addr"
    --spdk_list "$spdk_targets"
  )
  if [[ "$DRY_RUN" == "1" ]]; then
    log_info "[dry-run] block_nof_register: $(printf '%q ' "${cmd[@]}")"
    return 0
  fi

  log_info "registering NoF SSD targets onto block Master (${master_addr}): ${spdk_targets}"
  "${cmd[@]}"
}

if [[ "$START_BLOCK" == "1" ]]; then
  start_master "block" \
    "$BLOCK_MASTER_RPC_PORT" "$BLOCK_MASTER_METRICS_PORT" "$BLOCK_METADATA_HTTP_PORT" \
    "$BLOCK_EVICTION_HIGH_WATERMARK" "$BLOCK_EVICTION_RATIO" "$BLOCK_DEFAULT_KV_LEASE_TTL_MS" \
    "$BLOCK_SEGMENT_TYPE"
fi

if [[ "$START_SWA" == "1" ]]; then
  start_master "swa" \
    "$SWA_MASTER_RPC_PORT" "$SWA_MASTER_METRICS_PORT" "$SWA_METADATA_HTTP_PORT" \
    "$SWA_EVICTION_HIGH_WATERMARK" "$SWA_EVICTION_RATIO" "$SWA_DEFAULT_KV_LEASE_TTL_MS" \
    "$SWA_SEGMENT_TYPE"
fi

OTHER_FOR_BLOCK=""
OTHER_FOR_SWA=""
if [[ "$START_BLOCK" == "1" && "$START_SWA" == "1" ]]; then
  OTHER_FOR_BLOCK="$SWA_ADMIN_URL"
  OTHER_FOR_SWA="$BLOCK_ADMIN_URL"
fi

if [[ "$START_BLOCK" == "1" ]]; then
  if [[ "$BLOCK_SEGMENT_TYPE" == "nof_ssd" ]]; then
    register_block_nof_segments "$BLOCK_MASTER_ADDR" "$BLOCK_NOF_SPDK_TARGETS"
    if (( BLOCK_SEGMENT_BYTES > 0 )); then
      log_info "block pool also mounting optional DRAM segment (${BLOCK_SEGMENT_BYTES}B)"
      start_store_service "block" \
        "$BLOCK_STORE_EP" "$BLOCK_MASTER_ADDR" "$BLOCK_METADATA_SERVER" \
        "$BLOCK_SEGMENT_BYTES" "$BLOCK_LOCAL_BUFFER_BYTES" "$BLOCK_STORE_HTTP_PORT" \
        "$BLOCK_STORE_ASCEND_DEVICE" "$BLOCK_STORE_ASCEND_BASE_PORT" "$BLOCK_STORE_HCCL_PORT_RANGE" \
        "$BLOCK_ADMIN_URL" "$OTHER_FOR_BLOCK"
    fi
  else
    start_store_service "block" \
      "$BLOCK_STORE_EP" "$BLOCK_MASTER_ADDR" "$BLOCK_METADATA_SERVER" \
      "$BLOCK_SEGMENT_BYTES" "$BLOCK_LOCAL_BUFFER_BYTES" "$BLOCK_STORE_HTTP_PORT" \
      "$BLOCK_STORE_ASCEND_DEVICE" "$BLOCK_STORE_ASCEND_BASE_PORT" "$BLOCK_STORE_HCCL_PORT_RANGE" \
      "$BLOCK_ADMIN_URL" "$OTHER_FOR_BLOCK"
  fi
fi

if [[ "$START_SWA" == "1" ]]; then
  start_store_service "swa" \
    "$SWA_STORE_EP" "$SWA_MASTER_ADDR" "$SWA_METADATA_SERVER" \
    "$SWA_SEGMENT_BYTES" "$SWA_LOCAL_BUFFER_BYTES" "$SWA_STORE_HTTP_PORT" \
    "$SWA_STORE_ASCEND_DEVICE" "$SWA_STORE_ASCEND_BASE_PORT" "$SWA_STORE_HCCL_PORT_RANGE" \
    "$SWA_ADMIN_URL" "$OTHER_FOR_SWA"
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log_info "[dry-run] dual-pool configuration validated cleanly"
  exit 0
fi

cat >"$RUN_DIR/cluster.env" <<EOF
PRESET_NAME="${PRESET_NAME}"
PROTOCOL="${PROTOCOL}"
HOST_IP="${HOST_IP}"
METADATA_MODE="${METADATA_MODE}"
BLOCK_SEGMENT_TYPE="${BLOCK_SEGMENT_TYPE}"
BLOCK_REPLICA_NUM="${BLOCK_REPLICA_NUM}"
BLOCK_NOF_REPLICA_NUM="${BLOCK_NOF_REPLICA_NUM}"
BLOCK_MASTER_ADDR="${BLOCK_MASTER_ADDR}"
BLOCK_ADMIN_URL="${BLOCK_ADMIN_URL}"
BLOCK_METADATA_SERVER="${BLOCK_METADATA_SERVER}"
BLOCK_SEGMENT_BYTES="${BLOCK_SEGMENT_BYTES}"
BLOCK_WORKER_GLOBAL_SEGMENT_SIZE="${BLOCK_WORKER_GLOBAL_SEGMENT_SIZE}"
BLOCK_WORKER_EP="${HOST_IP}:${BLOCK_WORKER_TE_PORT}"
SWA_SEGMENT_TYPE="${SWA_SEGMENT_TYPE}"
SWA_REPLICA_NUM="${SWA_REPLICA_NUM}"
SWA_NOF_REPLICA_NUM="${SWA_NOF_REPLICA_NUM}"
SWA_MASTER_ADDR="${SWA_MASTER_ADDR}"
SWA_ADMIN_URL="${SWA_ADMIN_URL}"
SWA_METADATA_SERVER="${SWA_METADATA_SERVER}"
SWA_SEGMENT_BYTES="${SWA_SEGMENT_BYTES}"
SWA_WORKER_GLOBAL_SEGMENT_SIZE="${SWA_WORKER_GLOBAL_SEGMENT_SIZE}"
SWA_WORKER_EP="${HOST_IP}:${SWA_WORKER_TE_PORT}"
EOF

log_info "dual-pool cluster READY; runtime summary written to $RUN_DIR/cluster.env"
