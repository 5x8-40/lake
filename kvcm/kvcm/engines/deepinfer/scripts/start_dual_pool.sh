#!/usr/bin/env bash
# Start isolated dual-pool Mooncake services (block pool + SWA pool) for DeepInfer.
#
# Usage:
#   bash start_dual_pool.sh [--preset smoke|small-16g|small-64g] \
#       [--protocol tcp|rdma|ascend] [--host-ip <ip>] \
#       [--metadata-mode p2p|http] [--store-mode python|service] \
#       [--block-only | --swa-only] [--dry-run]
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"

PRESET="${PRESET:-smoke}"
DRY_RUN="${DRY_RUN:-0}"
START_BLOCK=1
START_SWA=1
STORE_SERVICE_MODE="${STORE_SERVICE_MODE:-python}"
CLI_PROTOCOL=""
CLI_HOST_IP=""
CLI_METADATA_MODE=""
CLI_DEVICE_NAME=""

usage() {
  cat <<'EOF'
Usage: start_dual_pool.sh [OPTIONS]

Options:
  --preset <name|path>     smoke (1GiB/1GiB) | small-16g (16GiB/2GiB) | small-64g (64GiB/4GiB) | env file
  --protocol <proto>       tcp | rdma | ascend (default from preset: tcp)
  --device-name <dev>      RDMA/HCA device name (optional)
  --host-ip <ip>           Bind/advertise IPv4 (default: 127.0.0.1 for tcp, auto non-loopback for ascend/rdma)
  --metadata-mode <mode>   p2p (P2PHANDSHAKE) | http (per-pool embedded HTTP metadata server)
  --store-mode <mode>      python (store_segment_holder.py, default) | service (mooncake.mooncake_store_service)
  --run-dir <dir>          Runtime dir for pids/logs/conf (default: /tmp/deepinfer-mooncake)
  --block-only             Start only block pool (Master + Store Service)
  --swa-only               Start only SWA pool (Master + Store Service)
  --dry-run                Validate isolation and print commands without launching
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --preset) PRESET="$2"; shift 2 ;;
    --protocol) CLI_PROTOCOL="$2"; shift 2 ;;
    --device-name) CLI_DEVICE_NAME="$2"; shift 2 ;;
    --host-ip) CLI_HOST_IP="$2"; shift 2 ;;
    --metadata-mode) CLI_METADATA_MODE="$2"; shift 2 ;;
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

if [[ "$METADATA_MODE" != "p2p" && "$METADATA_MODE" != "http" ]]; then
  log_err "invalid --metadata-mode '$METADATA_MODE' (expected: p2p | http)"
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

if [[ "$METADATA_MODE" == "http" ]]; then
  BLOCK_METADATA_SERVER="http://${HOST_IP}:${BLOCK_METADATA_HTTP_PORT}/metadata"
  SWA_METADATA_SERVER="http://${HOST_IP}:${SWA_METADATA_HTTP_PORT}/metadata"
else
  BLOCK_METADATA_SERVER="P2PHANDSHAKE"
  SWA_METADATA_SERVER="P2PHANDSHAKE"
fi

BLOCK_STORE_EP="${HOST_IP}:${BLOCK_STORE_TE_PORT}"
SWA_STORE_EP="${HOST_IP}:${SWA_STORE_TE_PORT}"

log_info "preset=$PRESET_NAME protocol=$PROTOCOL host_ip=$HOST_IP metadata=$METADATA_MODE store_mode=$STORE_SERVICE_MODE"
log_info "  block: master=$BLOCK_MASTER_ADDR admin=$BLOCK_ADMIN_URL meta=$BLOCK_METADATA_SERVER seg=$BLOCK_STORE_EP (${BLOCK_SEGMENT_BYTES}B)"
log_info "  swa  : master=$SWA_MASTER_ADDR admin=$SWA_ADMIN_URL meta=$SWA_METADATA_SERVER seg=$SWA_STORE_EP (${SWA_SEGMENT_BYTES}B)"

if [[ "$DRY_RUN" != "1" ]]; then
  ensure_runtime_dirs
  setup_mooncake_ld_path
  if ! command -v "$MC_MASTER_BIN" >/dev/null 2>&1; then
    log_err "cannot find '$MC_MASTER_BIN' in PATH (install mooncake or set MC_MASTER_BIN)"
    exit 1
  fi
fi

build_master_cmd() {
  local pool="$1" rpc_port="$2" metrics_port="$3" meta_port="$4" hw="$5" ratio="$6" lease_ms="$7"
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
  if [[ "$METADATA_MODE" == "http" ]]; then
    cmd+=(
      "--enable_http_metadata_server=true"
      "--http_metadata_server_host=${HOST_IP}"
      "--http_metadata_server_port=${meta_port}"
    )
  fi
  printf '%q ' "${cmd[@]}"
  printf '\n'
}

start_master() {
  local pool="$1" rpc_port="$2" metrics_port="$3" meta_port="$4" hw="$5" ratio="$6" lease_ms="$7"
  local pidfile="$PID_DIR/${pool}_master.pid"
  local logfile="$LOG_DIR/${pool}_master.log"
  local cmd_str
  cmd_str=$(build_master_cmd "$pool" "$rpc_port" "$metrics_port" "$meta_port" "$hw" "$ratio" "$lease_ms")

  if [[ "$DRY_RUN" == "1" ]]; then
    log_info "[dry-run] ${pool}_master: $cmd_str"
    return 0
  fi

  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    log_info "${pool}_master already running (pid=$(cat "$pidfile"))"
    return 0
  fi

  log_info "starting ${pool}_master on ${HOST_IP}:${rpc_port} (metrics :${metrics_port})"
  nohup bash -c "exec $cmd_str" >>"$logfile" 2>&1 &
  echo $! >"$pidfile"
  wait_for_port "${pool}_master" "$HOST_IP" "$rpc_port" 30
  if [[ "$METADATA_MODE" == "http" ]]; then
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

if [[ "$START_BLOCK" == "1" ]]; then
  start_master "block" \
    "$BLOCK_MASTER_RPC_PORT" "$BLOCK_MASTER_METRICS_PORT" "$BLOCK_METADATA_HTTP_PORT" \
    "$BLOCK_EVICTION_HIGH_WATERMARK" "$BLOCK_EVICTION_RATIO" "$BLOCK_DEFAULT_KV_LEASE_TTL_MS"
fi

if [[ "$START_SWA" == "1" ]]; then
  start_master "swa" \
    "$SWA_MASTER_RPC_PORT" "$SWA_MASTER_METRICS_PORT" "$SWA_METADATA_HTTP_PORT" \
    "$SWA_EVICTION_HIGH_WATERMARK" "$SWA_EVICTION_RATIO" "$SWA_DEFAULT_KV_LEASE_TTL_MS"
fi

OTHER_FOR_BLOCK=""
OTHER_FOR_SWA=""
if [[ "$START_BLOCK" == "1" && "$START_SWA" == "1" ]]; then
  OTHER_FOR_BLOCK="$SWA_ADMIN_URL"
  OTHER_FOR_SWA="$BLOCK_ADMIN_URL"
fi

if [[ "$START_BLOCK" == "1" ]]; then
  start_store_service "block" \
    "$BLOCK_STORE_EP" "$BLOCK_MASTER_ADDR" "$BLOCK_METADATA_SERVER" \
    "$BLOCK_SEGMENT_BYTES" "$BLOCK_LOCAL_BUFFER_BYTES" "$BLOCK_STORE_HTTP_PORT" \
    "$BLOCK_STORE_ASCEND_DEVICE" "$BLOCK_STORE_ASCEND_BASE_PORT" "$BLOCK_STORE_HCCL_PORT_RANGE" \
    "$BLOCK_ADMIN_URL" "$OTHER_FOR_BLOCK"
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
BLOCK_MASTER_ADDR="${BLOCK_MASTER_ADDR}"
BLOCK_ADMIN_URL="${BLOCK_ADMIN_URL}"
BLOCK_METADATA_SERVER="${BLOCK_METADATA_SERVER}"
BLOCK_SEGMENT_BYTES="${BLOCK_SEGMENT_BYTES}"
BLOCK_WORKER_EP="${HOST_IP}:${BLOCK_WORKER_TE_PORT}"
SWA_MASTER_ADDR="${SWA_MASTER_ADDR}"
SWA_ADMIN_URL="${SWA_ADMIN_URL}"
SWA_METADATA_SERVER="${SWA_METADATA_SERVER}"
SWA_SEGMENT_BYTES="${SWA_SEGMENT_BYTES}"
SWA_WORKER_EP="${HOST_IP}:${SWA_WORKER_TE_PORT}"
EOF

log_info "dual-pool cluster READY; runtime summary written to $RUN_DIR/cluster.env"
