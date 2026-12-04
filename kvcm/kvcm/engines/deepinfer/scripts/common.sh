#!/usr/bin/env bash
# Shared shell helpers for DeepInfer dual-pool Mooncake scripts.
# Sourced by start_dual_pool.sh / stop_dual_pool.sh / add_segment_node.sh.

DEEPINFER_SCRIPTS_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RUN_DIR="${RUN_DIR:-/tmp/deepinfer-mooncake}"
LOG_DIR="${LOG_DIR:-$RUN_DIR/logs}"
PID_DIR="${PID_DIR:-$RUN_DIR/pids}"
CONF_DIR="${CONF_DIR:-$RUN_DIR/conf}"
MC_MASTER_BIN="${MC_MASTER_BIN:-mooncake_master}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

log_info() {
  printf '[deepinfer-mc] %s\n' "$*"
}

log_err() {
  printf '[deepinfer-mc] ERROR: %s\n' "$*" >&2
}

ensure_runtime_dirs() {
  mkdir -p "$LOG_DIR" "$PID_DIR" "$CONF_DIR"
}

setup_mooncake_ld_path() {
  local mc_py
  mc_py=$("$PYTHON_BIN" -c 'import mooncake, os; print(os.path.dirname(mooncake.__file__))' 2>/dev/null || true)
  if [[ -n "$mc_py" ]]; then
    export LD_LIBRARY_PATH="${mc_py}:${LD_LIBRARY_PATH:-}"
  fi
}

detect_host_ip() {
  local protocol="${1:-tcp}"
  if [[ -n "${HOST_IP:-}" ]]; then
    printf '%s\n' "$HOST_IP"
    return 0
  fi
  if [[ "$protocol" == "tcp" ]]; then
    printf '127.0.0.1\n'
    return 0
  fi
  # Ascend / RDMA requires a real non-loopback IPv4 address.
  local ip
  ip=$("$PYTHON_BIN" - <<'PY'
import socket
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("8.8.8.8", 80))
    ip = s.getsockname()[0]
    s.close()
    if ip and not ip.startswith("127."):
        print(ip)
        raise SystemExit(0)
except OSError:
    pass
for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
    ip = info[4][0]
    if not ip.startswith("127."):
        print(ip)
        raise SystemExit(0)
print("127.0.0.1")
PY
)
  printf '%s\n' "$ip"
}

load_preset() {
  local preset="${1:-smoke}"
  local file=""
  case "$preset" in
    smoke) file="$DEEPINFER_SCRIPTS_DIR/presets/smoke.env" ;;
    small|small-16g|small_16g) file="$DEEPINFER_SCRIPTS_DIR/presets/small_16g.env" ;;
    small-64g|small_64g) file="$DEEPINFER_SCRIPTS_DIR/presets/small_64g.env" ;;
    block-nof-ssd|block_nof_ssd|nof-ssd|nof_ssd)
      file="$DEEPINFER_SCRIPTS_DIR/presets/block_nof_ssd.env"
      ;;
    *)
      if [[ -f "$preset" ]]; then
        file="$preset"
      else
        log_err "unknown preset '$preset' (expected: smoke | small-16g | small-64g | block-nof-ssd | <path>)"
        return 2
      fi
      ;;
  esac
  # shellcheck disable=SC1090
  source "$file"
}

is_non_negative_int() {
  local val="$1"
  [[ "$val" =~ ^[0-9]+$ ]]
}

validate_dual_pool_isolation() {
  local block_type="${BLOCK_SEGMENT_TYPE:-dram}"
  local swa_type="${SWA_SEGMENT_TYPE:-dram}"

  if [[ "$block_type" != "dram" && "$block_type" != "nof_ssd" ]]; then
    log_err "BLOCK_SEGMENT_TYPE must be 'dram' or 'nof_ssd', got '$block_type'"
    return 2
  fi
  if [[ "$swa_type" != "dram" ]]; then
    log_err "SWA_SEGMENT_TYPE must remain 'dram' (got '$swa_type')"
    return 2
  fi

  local ports=(
    "BLOCK_MASTER_RPC_PORT:$BLOCK_MASTER_RPC_PORT"
    "BLOCK_MASTER_METRICS_PORT:$BLOCK_MASTER_METRICS_PORT"
    "BLOCK_STORE_TE_PORT:$BLOCK_STORE_TE_PORT"
    "BLOCK_WORKER_TE_PORT:$BLOCK_WORKER_TE_PORT"
    "SWA_MASTER_RPC_PORT:$SWA_MASTER_RPC_PORT"
    "SWA_MASTER_METRICS_PORT:$SWA_MASTER_METRICS_PORT"
    "SWA_STORE_TE_PORT:$SWA_STORE_TE_PORT"
    "SWA_WORKER_TE_PORT:$SWA_WORKER_TE_PORT"
  )
  if [[ "${METADATA_MODE:-p2p}" == "http" && -z "${CLI_BLOCK_METADATA_SERVER:-}" && -z "${CLI_SWA_METADATA_SERVER:-}" ]]; then
    ports+=(
      "BLOCK_METADATA_HTTP_PORT:$BLOCK_METADATA_HTTP_PORT"
      "SWA_METADATA_HTTP_PORT:$SWA_METADATA_HTTP_PORT"
    )
  fi
  if [[ "${STORE_SERVICE_MODE:-python}" == "service" ]]; then
    ports+=(
      "BLOCK_STORE_HTTP_PORT:$BLOCK_STORE_HTTP_PORT"
      "SWA_STORE_HTTP_PORT:$SWA_STORE_HTTP_PORT"
    )
  fi

  local -A seen=()
  local item name port
  for item in "${ports[@]}"; do
    name="${item%%:*}"
    port="${item##*:}"
    if [[ ! "$port" =~ ^[0-9]+$ ]] || (( port < 1 || port > 65535 )); then
      log_err "invalid port $name=$port"
      return 2
    fi
    if [[ -n "${seen[$port]:-}" ]]; then
      log_err "port collision detected: $name and ${seen[$port]} both use :$port"
      return 2
    fi
    seen[$port]="$name"
  done

  if ! is_non_negative_int "${BLOCK_SEGMENT_BYTES:-}"; then
    log_err "BLOCK_SEGMENT_BYTES must be a non-negative integer, got '${BLOCK_SEGMENT_BYTES:-}'"
    return 2
  fi
  if [[ "$block_type" == "dram" ]] && (( BLOCK_SEGMENT_BYTES <= 0 )); then
    log_err "BLOCK_SEGMENT_BYTES must be > 0 when BLOCK_SEGMENT_TYPE=dram"
    return 2
  fi
  if ! is_non_negative_int "${SWA_SEGMENT_BYTES:-}" || (( SWA_SEGMENT_BYTES <= 0 )); then
    log_err "SWA_SEGMENT_BYTES must be a positive integer, got '${SWA_SEGMENT_BYTES:-}'"
    return 2
  fi

  local block_worker_seg="${BLOCK_WORKER_GLOBAL_SEGMENT_SIZE:-0}"
  local swa_worker_seg="${SWA_WORKER_GLOBAL_SEGMENT_SIZE:-0}"
  if ! is_non_negative_int "$block_worker_seg"; then
    log_err "BLOCK_WORKER_GLOBAL_SEGMENT_SIZE must be >= 0 (got '$block_worker_seg')"
    return 2
  fi
  if ! is_non_negative_int "$swa_worker_seg"; then
    log_err "SWA_WORKER_GLOBAL_SEGMENT_SIZE must be >= 0 (got '$swa_worker_seg')"
    return 2
  fi

  local block_rep="${BLOCK_REPLICA_NUM:-1}"
  local block_nof_rep="${BLOCK_NOF_REPLICA_NUM:-0}"
  if ! is_non_negative_int "$block_rep" || ! is_non_negative_int "$block_nof_rep"; then
    log_err "BLOCK_REPLICA_NUM and BLOCK_NOF_REPLICA_NUM must be non-negative integers"
    return 2
  fi
  if [[ "$block_type" == "nof_ssd" ]] && (( block_nof_rep < 1 )); then
    log_err "BLOCK_NOF_REPLICA_NUM must be >= 1 when BLOCK_SEGMENT_TYPE=nof_ssd"
    return 2
  fi
  if [[ "$block_type" == "dram" ]] && (( block_nof_rep > 0 )); then
    log_err "BLOCK_NOF_REPLICA_NUM must be 0 when BLOCK_SEGMENT_TYPE=dram"
    return 2
  fi
  if (( block_rep + block_nof_rep < 1 )); then
    log_err "BLOCK_REPLICA_NUM + BLOCK_NOF_REPLICA_NUM must be >= 1"
    return 2
  fi
}

validate_metadata_server_isolation() {
  local mode="$1" block_meta="$2" swa_meta="$3"
  if [[ "$mode" == "p2p" ]]; then
    return 0
  fi
  if [[ -z "$block_meta" || -z "$swa_meta" ]]; then
    log_err "metadata-mode=$mode requires both --block-metadata-server and --swa-metadata-server"
    return 2
  fi
  if [[ "$block_meta" != "P2PHANDSHAKE" && "$block_meta" == "$swa_meta" ]]; then
    log_err "metadata server collision: block and swa must not share the same centralized metadata endpoint ('$block_meta'); use separate instances or isolated namespaces/DBs"
    return 2
  fi
}

port_open() {
  local host="$1" port="$2"
  "$PYTHON_BIN" - "$host" "$port" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.5)
try:
    s.connect((host, port))
    raise SystemExit(0)
except Exception:
    raise SystemExit(1)
finally:
    s.close()
PY
}

wait_for_port() {
  local name="$1" host="$2" port="$3" timeout_s="${4:-30}"
  local elapsed=0
  while (( elapsed < timeout_s * 2 )); do
    if port_open "$host" "$port"; then
      return 0
    fi
    sleep 0.5
    elapsed=$((elapsed + 1))
  done
  log_err "$name failed to listen on ${host}:${port} within ${timeout_s}s"
  return 1
}

wait_for_segment_registered() {
  local pool="$1" admin_url="$2" expected_segment="$3" other_admin_url="${4:-}" timeout_s="${5:-30}"
  "$PYTHON_BIN" - "$pool" "$admin_url" "$expected_segment" "$other_admin_url" "$timeout_s" <<'PY'
import sys, time, urllib.request

pool, admin_url, expected, other_url, timeout_s = (
    sys.argv[1],
    sys.argv[2].rstrip("/"),
    sys.argv[3],
    sys.argv[4].rstrip("/"),
    int(sys.argv[5]),
)
deadline = time.monotonic() + timeout_s
last_segs = []
while time.monotonic() < deadline:
    try:
        body = urllib.request.urlopen(f"{admin_url}/get_all_segments", timeout=2).read().decode()
        segs = [line.strip() for line in body.splitlines() if line.strip()]
        last_segs = segs
        if any(expected in seg for seg in segs):
            if other_url:
                try:
                    other_body = urllib.request.urlopen(
                        f"{other_url}/get_all_segments", timeout=2
                    ).read().decode()
                    other_segs = [line.strip() for line in other_body.splitlines() if line.strip()]
                    if any(expected in seg for seg in other_segs):
                        print(
                            f"ERROR: segment {expected} unexpectedly registered on opposite pool ({other_url})",
                            file=sys.stderr,
                        )
                        raise SystemExit(3)
                except SystemExit:
                    raise
                except Exception:
                    pass
            raise SystemExit(0)
    except SystemExit:
        raise
    except Exception:
        pass
    time.sleep(0.5)

print(
    f"ERROR: [{pool}] segment {expected} not seen at {admin_url}/get_all_segments "
    f"within {timeout_s}s (last={last_segs})",
    file=sys.stderr,
)
raise SystemExit(1)
PY
}

master_port_flag() {
  if "$MC_MASTER_BIN" --help 2>&1 | grep -q -- '--rpc_port'; then
    printf -- '--rpc_port\n'
  else
    printf -- '--port\n'
  fi
}

master_supports_flag() {
  local flag="$1"
  "$MC_MASTER_BIN" --help 2>&1 | grep -q -- "$flag"
}

stop_pidfile() {
  local name="$1" pidfile="$2" force="${3:-0}"
  if [[ ! -f "$pidfile" ]]; then
    log_info "stop $name: no pidfile ($pidfile)"
    return 0
  fi
  local pid
  pid=$(cat "$pidfile" 2>/dev/null || true)
  if [[ -z "$pid" ]]; then
    rm -f "$pidfile"
    return 0
  fi
  if kill -0 "$pid" 2>/dev/null; then
    log_info "stopping $name (pid=$pid)"
    if [[ "$force" == "1" ]]; then
      kill -9 "$pid" 2>/dev/null || true
    else
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 30); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.2
      done
      if kill -0 "$pid" 2>/dev/null; then
        log_info "$name (pid=$pid) still alive after grace period; sending SIGKILL"
        kill -9 "$pid" 2>/dev/null || true
      fi
    fi
  else
    log_info "stop $name: pid=$pid already exited"
  fi
  rm -f "$pidfile"
}
