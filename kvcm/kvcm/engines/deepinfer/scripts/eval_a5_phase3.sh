#!/usr/bin/env bash
# Reproducible Ascend A5 8-card Phase 3 dual-pool Mooncake evaluation & eviction isolation script.
#
# Covers:
#   1. Clean restart of dual-pool Mooncake (block + SWA) and 8-card DeepInfer serve.py
#      (auto-probes model path env var, sources CANN set_env.sh outside `set -eu`, sets PD_TRANSFER=off).
#   2. 4.5k / 10k / 16k x 3 trials streaming TTFT + exact field recall benchmark across DP0/DP1/DP2.
#   3. Assertion of `put_batch unavailable count == 0` and Block/SWA Master dual-pool metric isolation.
#   4. Real eviction isolation test: `torch.npu.set_device(0)` + OpenSSL 3 RTLD_GLOBAL preload +
#      `MooncakeDistributedStore.put_from` (4 MiB registered buffer) flooding >16 GiB into Block pool,
#      asserting Block Master `master_evicted_key_count > 0` while SWA Master has 0 evictions and 0 key delta.
#
# All parameters can be overridden via environment variables or CLI flags.
# Run with `--dry-run` to validate configuration and print the execution plan without modifying running services.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/common.sh"

# ---------------------------------------------------------------------------
# Configurable parameters (env-overridable)
# ---------------------------------------------------------------------------
KVCM_DIR="${KVCM_DIR:-$(cd "$SCRIPT_DIR/../../../.." && pwd)}"
DEEPINFER_DIR="${DEEPINFER_DIR:-/home/ma-user/AscendCloud/DeepInfer}"
PRESET="${PRESET:-small-16g}"
PROTOCOL="${PROTOCOL:-tcp}"
DEVICE_NAME="${DEVICE_NAME:-}"
HOST_IP="${HOST_IP:-}"

MODEL_PATH="${MODEL_PATH:-}"
CANN_ENV_SCRIPT="${CANN_ENV_SCRIPT:-}"
ENGRAM_HOST_DIR="${ENGRAM_HOST_DIR:-/dev/shm/engram_host}"
CLEAN_SHM_KVSTORE="${CLEAN_SHM_KVSTORE:-1}"

SERVE_PORT="${SERVE_PORT:-8000}"
DP_BASE_PORT="${DP_BASE_PORT:-18100}"
EP_SIZE="${EP_SIZE:-8}"
DATA_PARALLEL_SIZE="${DATA_PARALLEL_SIZE:-8}"
CP_SIZE="${CP_SIZE:-1}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-16}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
SERVE_READY_TIMEOUT_SEC="${SERVE_READY_TIMEOUT_SEC:-420}"
SERVE_CMD="${SERVE_CMD:-}"
SERVE_EXTRA_ARGS="${SERVE_EXTRA_ARGS:-}"

RUN_DIR="${RUN_DIR:-/tmp/deepinfer-mooncake}"
EVAL_LOG_DIR="${EVAL_LOG_DIR:-/tmp/deepinfer-eval-a5}"

TRIALS="${TRIALS:-3}"
CONTEXT_SPECS="${CONTEXT_SPECS:-4.5k:80,10k:180,16k:290}"
BENCH_MAX_TOKENS="${BENCH_MAX_TOKENS:-20}"

EVICTION_TARGET_GIB="${EVICTION_TARGET_GIB:-16.5}"
EVICTION_CHUNK_MIB="${EVICTION_CHUNK_MIB:-4}"
EVICTION_ASCEND_DEVICE="${EVICTION_ASCEND_DEVICE:-0}"
EVICTION_CLIENT_PORT="${EVICTION_CLIENT_PORT:-18199}"
EVICTION_LOCAL_BUF_MIB="${EVICTION_LOCAL_BUF_MIB:-64}"

DRY_RUN="${DRY_RUN:-0}"
SKIP_RESTART="${SKIP_RESTART:-0}"
SKIP_BENCH="${SKIP_BENCH:-0}"
SKIP_EVICTION="${SKIP_EVICTION:-0}"

usage() {
  cat <<'EOF'
Usage: eval_a5_phase3.sh [OPTIONS]

Options:
  --host-ip <ip>             Bind/advertise IPv4 (default: auto-detected non-loopback IPv4)
  --model-path <dir>         Model weights path (default: auto-probed from env / /data/models/DeepSeek-V4.1-Flash-1017)
  --deepinfer-dir <dir>      DeepInfer repo directory (default: /home/ma-user/AscendCloud/DeepInfer)
  --kvcm-dir <dir>           lake/kvcm directory (default: auto-resolved from script path)
  --preset <name|path>       Dual-pool preset (default: small-16g)
  --protocol <proto>         tcp | ascend | rdma (default: tcp; switch to ascend when CANN/driver HIXL aligned)
  --device-name <dev>        Optional RDMA/HCA device name
  --cann-env <path>          CANN set_env.sh path (default: auto-probe /cann_9.2.0/cann/set_env.sh etc.)
  --run-dir <dir>            Mooncake runtime dir (default: /tmp/deepinfer-mooncake)
  --eval-log-dir <dir>       Evaluation logs and JSON outputs dir (default: /tmp/deepinfer-eval-a5)
  --trials <n>               Number of trials per context length tier (default: 3)
  --eviction-gib <num>       GiB to flood into Block pool for eviction isolation test (default: 16.5)
  --skip-restart             Reuse already running Mooncake cluster and 8-card serve.py
  --skip-bench               Skip streaming TTFT & recall benchmark
  --skip-eviction            Skip >16 GiB Block pool eviction isolation test
  --dry-run                  Validate configuration and print planned actions without executing
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host-ip) HOST_IP="$2"; shift 2 ;;
    --model-path) MODEL_PATH="$2"; shift 2 ;;
    --deepinfer-dir) DEEPINFER_DIR="$2"; shift 2 ;;
    --kvcm-dir) KVCM_DIR="$2"; shift 2 ;;
    --preset) PRESET="$2"; shift 2 ;;
    --protocol) PROTOCOL="$2"; shift 2 ;;
    --device-name) DEVICE_NAME="$2"; shift 2 ;;
    --cann-env) CANN_ENV_SCRIPT="$2"; shift 2 ;;
    --run-dir) RUN_DIR="$2"; shift 2 ;;
    --eval-log-dir) EVAL_LOG_DIR="$2"; shift 2 ;;
    --trials) TRIALS="$2"; shift 2 ;;
    --eviction-gib) EVICTION_TARGET_GIB="$2"; shift 2 ;;
    --skip-restart) SKIP_RESTART=1; shift ;;
    --skip-bench) SKIP_BENCH=1; shift ;;
    --skip-eviction) SKIP_EVICTION=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) log_err "unknown argument: $1"; usage >&2; exit 2 ;;
  esac
done

# ---------------------------------------------------------------------------
# Resolve preset ports, HOST_IP, MODEL_PATH, and CANN set_env.sh
# ---------------------------------------------------------------------------
load_preset "$PRESET"

if [[ -z "$HOST_IP" ]]; then
  HOST_IP=$(detect_host_ip "$PROTOCOL")
fi
if [[ "$PROTOCOL" == "ascend" && "$HOST_IP" == 127.* ]]; then
  log_err "PROTOCOL=ascend requires a non-loopback HOST_IP (got '$HOST_IP')"
  exit 2
fi

probe_model_path() {
  local cand
  for cand in \
    "${MODEL_PATH:-}" \
    "${DEEPINFER_MODEL_PATH:-}" \
    "${DEEPSEEK_MODEL_PATH:-}" \
    "${MODEL_DIR:-}" \
    "${CHECKPOINT_PATH:-}" \
    "/data/models/DeepSeek-V4.1-Flash-1017" \
    "/models/DeepSeek-V4.1-Flash-1017"; do
    if [[ -n "$cand" && -d "$cand" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  if [[ -n "${MODEL_PATH:-}" ]]; then
    printf '%s\n' "$MODEL_PATH"
  else
    printf '/data/models/DeepSeek-V4.1-Flash-1017\n'
  fi
}

probe_cann_env_script() {
  local cand
  for cand in \
    "${CANN_ENV_SCRIPT:-}" \
    "/cann_9.2.0/cann/set_env.sh" \
    "/usr/local/Ascend/cann/set_env.sh" \
    "/usr/local/Ascend/ascend-toolkit/set_env.sh" \
    "/usr/local/Ascend/cann-9.1.0/set_env.sh"; do
    if [[ -n "$cand" && -f "$cand" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  printf '%s\n' "${CANN_ENV_SCRIPT:-/cann_9.2.0/cann/set_env.sh}"
}

MODEL_PATH=$(probe_model_path)
CANN_ENV_SCRIPT=$(probe_cann_env_script)

BLOCK_MASTER_ADDR="${HOST_IP}:${BLOCK_MASTER_RPC_PORT}"
SWA_MASTER_ADDR="${HOST_IP}:${SWA_MASTER_RPC_PORT}"
BLOCK_ADMIN_URL="http://${HOST_IP}:${BLOCK_MASTER_METRICS_PORT}"
SWA_ADMIN_URL="http://${HOST_IP}:${SWA_MASTER_METRICS_PORT}"
HOOK_SHIM_DIR="${KVCM_DIR}/kvcm/engines/deepinfer/hook_shim"
SERVE_LOG="${EVAL_LOG_DIR}/serve.log"
SERVE_PIDFILE="${EVAL_LOG_DIR}/serve.pid"

log_info "=== Ascend A5 Phase 3 Dual-Pool Evaluation Plan ==="
log_info "  HOST_IP=${HOST_IP} PRESET=${PRESET} PROTOCOL=${PROTOCOL} DEVICE_NAME=${DEVICE_NAME:-<auto>}"
log_info "  MODEL_PATH=${MODEL_PATH}"
log_info "  DEEPINFER_DIR=${DEEPINFER_DIR}"
log_info "  KVCM_DIR=${KVCM_DIR}"
log_info "  CANN_ENV_SCRIPT=${CANN_ENV_SCRIPT}"
log_info "  BLOCK_MASTER=${BLOCK_MASTER_ADDR} (metrics ${BLOCK_ADMIN_URL})"
log_info "  SWA_MASTER=${SWA_MASTER_ADDR} (metrics ${SWA_ADMIN_URL})"
log_info "  ENGRAM_HOST_DIR=${ENGRAM_HOST_DIR} SERVE_PORT=${SERVE_PORT} DP_BASE_PORT=${DP_BASE_PORT}"
log_info "  TRIALS=${TRIALS} CONTEXT_SPECS=${CONTEXT_SPECS} EVICTION_TARGET_GIB=${EVICTION_TARGET_GIB}"

if [[ "$DRY_RUN" == "1" ]]; then
  start_args=(--preset "$PRESET" --protocol "$PROTOCOL" --host-ip "$HOST_IP" --run-dir "$RUN_DIR" --dry-run)
  if [[ -n "$DEVICE_NAME" ]]; then
    start_args+=(--device-name "$DEVICE_NAME")
  fi
  bash "$SCRIPT_DIR/start_dual_pool.sh" "${start_args[@]}"
  log_info "[dry-run] step 1: stop stale serve.py/multiprocessing.spawn -> start_dual_pool.sh -> source CANN env (without set -eu) -> launch 8-card serve.py with PD_TRANSFER=off, KVSTORE_DUAL_POOL=1, PYTHONPATH=${HOOK_SHIM_DIR}:${KVCM_DIR}"
  log_info "[dry-run] step 2: run ${CONTEXT_SPECS} x ${TRIALS} trials streaming TTFT & exact recall benchmark on DP0..DP2 (:${DP_BASE_PORT}..$((DP_BASE_PORT + 2)))"
  log_info "[dry-run] step 3: assert put_batch unavailable count == 0 and Block/SWA Master dual-pool metrics isolation"
  log_info "[dry-run] step 4: flood ${EVICTION_TARGET_GIB} GiB (${EVICTION_CHUNK_MIB} MiB registered buf) via torch.npu.set_device(${EVICTION_ASCEND_DEVICE}) + OpenSSL 3 RTLD_GLOBAL + put_from -> assert Block evicted_key_count > 0 and SWA evicted_key_count == 0, key_count delta == 0"
  log_info "[dry-run] eval_a5_phase3 configuration validated cleanly"
  exit 0
fi

mkdir -p "$EVAL_LOG_DIR"

# ---------------------------------------------------------------------------
# Helper: probe DeepInfer model env var name & CLI args
# ---------------------------------------------------------------------------
detect_model_env_var() {
  local ref_file=""
  if [[ -f "$DEEPINFER_DIR/run_deepinfer.sh" ]]; then
    ref_file="$DEEPINFER_DIR/run_deepinfer.sh"
  elif [[ -f "$DEEPINFER_DIR/serve.py" ]]; then
    ref_file="$DEEPINFER_DIR/serve.py"
  fi
  if [[ -n "$ref_file" ]]; then
    local var
    for var in DEEPINFER_MODEL_PATH MODEL_PATH MODEL_DIR CHECKPOINT_PATH DEEPSEEK_MODEL_PATH; do
      if grep -q "$var" "$ref_file" 2>/dev/null; then
        printf '%s\n' "$var"
        return 0
      fi
    done
  fi
  printf 'MODEL_PATH\n'
}

cleanup_stale_serve() {
  log_info "cleaning up stale serve.py and multiprocessing.spawn worker processes"
  if [[ -f "$SERVE_PIDFILE" ]]; then
    stop_pidfile "deepinfer_serve" "$SERVE_PIDFILE" 0
  fi
  pkill -f "serve\.py" 2>/dev/null || true
  pkill -f "multiprocessing\.spawn" 2>/dev/null || true
  sleep 2
  pkill -9 -f "serve\.py" 2>/dev/null || true
  pkill -9 -f "multiprocessing\.spawn" 2>/dev/null || true
  if [[ "$CLEAN_SHM_KVSTORE" == "1" && -d /dev/shm/deepinfer-kvstore ]]; then
    rm -rf /dev/shm/deepinfer-kvstore
  fi
}

source_cann_env_safely() {
  local env_file="$1"
  if [[ ! -f "$env_file" ]]; then
    log_info "CANN env script not found at ${env_file}; continuing with current environment"
    return 0
  fi
  log_info "sourcing CANN env without set -eu: ${env_file}"
  set +eu
  # shellcheck disable=SC1090
  source "$env_file"
  set -euo pipefail
}

wait_for_serve_ready() {
  local timeout_s="$1"
  log_info "waiting up to ${timeout_s}s for 8-card serve.py (Router :${SERVE_PORT}, DP0..DP2 :${DP_BASE_PORT}..$((DP_BASE_PORT + 2)))"
  "$PYTHON_BIN" -u - "$SERVE_PORT" "$DP_BASE_PORT" "$SERVE_LOG" "$SERVE_PIDFILE" "$timeout_s" <<'PY'
import os
import socket
import sys
import time
import urllib.request

serve_port = int(sys.argv[1])
dp_base = int(sys.argv[2])
serve_log = sys.argv[3]
pidfile = sys.argv[4]
timeout_s = int(sys.argv[5])

ports = [serve_port, dp_base, dp_base + 1, dp_base + 2]
deadline = time.monotonic() + timeout_s


def pid_alive() -> bool:
    if not os.path.isfile(pidfile):
        return True
    try:
        pid = int(open(pidfile, encoding="utf-8").read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def port_ready(port: int) -> bool:
    for path in ("/health", "/v1/models", "/"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=1.5) as resp:
                if resp.status < 500:
                    return True
        except Exception:
            pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except Exception:
        return False
    finally:
        s.close()


while time.monotonic() < deadline:
    if not pid_alive():
        print(f"ERROR: serve.py exited prematurely; check {serve_log}", file=sys.stderr, flush=True)
        raise SystemExit(1)
    if all(port_ready(p) for p in ports):
        ready_count = 0
        if os.path.isfile(serve_log):
            text = open(serve_log, encoding="utf-8", errors="replace").read()
            ready_count = text.count("[ExtKVStore] ready=True")
        print(
            f"[deepinfer-eval] serve.py ready on ports {ports} ([ExtKVStore] ready=True count={ready_count})",
            flush=True,
        )
        raise SystemExit(0)
    time.sleep(3)

print(
    f"ERROR: serve.py did not become ready within {timeout_s}s; check {serve_log}",
    file=sys.stderr,
    flush=True,
)
raise SystemExit(1)
PY
}

# ---------------------------------------------------------------------------
# Step 1: Clean restart of dual-pool Mooncake + 8-card serve.py
# ---------------------------------------------------------------------------
if [[ "$SKIP_RESTART" != "1" ]]; then
  log_info "=== Step 1: Clean restart of dual-pool Mooncake & 8-card serve.py ==="
  cleanup_stale_serve

  mkdir -p "$ENGRAM_HOST_DIR"
  export DEEPINFER_ENGRAM_HOST_DIR="$ENGRAM_HOST_DIR"

  bash "$SCRIPT_DIR/stop_dual_pool.sh" --run-dir "$RUN_DIR" || true
  start_args=(--preset "$PRESET" --protocol "$PROTOCOL" --host-ip "$HOST_IP" --run-dir "$RUN_DIR")
  if [[ -n "$DEVICE_NAME" ]]; then
    start_args+=(--device-name "$DEVICE_NAME")
  fi
  bash "$SCRIPT_DIR/start_dual_pool.sh" "${start_args[@]}"

  if [[ ! -d "$MODEL_PATH" ]]; then
    log_err "MODEL_PATH does not exist: ${MODEL_PATH} (set MODEL_PATH=/path/to/DeepSeek-V4.1-Flash-1017)"
    exit 1
  fi
  if [[ ! -d "$DEEPINFER_DIR" ]]; then
    log_err "DEEPINFER_DIR does not exist: ${DEEPINFER_DIR}"
    exit 1
  fi

  source_cann_env_safely "$CANN_ENV_SCRIPT"

  DETECTED_MODEL_VAR=$(detect_model_env_var)
  log_info "detected model env var=${DETECTED_MODEL_VAR}; exporting MODEL_PATH=${MODEL_PATH}"
  export MODEL_PATH
  export DEEPINFER_MODEL_PATH="$MODEL_PATH"
  export DEEPSEEK_MODEL_PATH="$MODEL_PATH"
  export MODEL_DIR="$MODEL_PATH"
  export CHECKPOINT_PATH="$MODEL_PATH"
  export "${DETECTED_MODEL_VAR}=${MODEL_PATH}"

  export EP_SIZE DATA_PARALLEL_SIZE CP_SIZE MAX_NUM_SEQS MAX_MODEL_LEN
  export PD_TRANSFER=off
  export ENABLE_EXTERNAL_KVSTORE=1
  export KVSTORE_L2_BACKEND=mooncake
  export KVSTORE_L2_MARKERS=0
  export KVSTORE_DUAL_POOL=1
  export MOONCAKE_PROTOCOL="$PROTOCOL"
  export MOONCAKE_HOST="$HOST_IP"
  export MOONCAKE_BLOCK_MASTER="$BLOCK_MASTER_ADDR"
  export MOONCAKE_BLOCK_META="P2PHANDSHAKE"
  export MOONCAKE_SWA_MASTER="$SWA_MASTER_ADDR"
  export MOONCAKE_SWA_META="P2PHANDSHAKE"
  export MOONCAKE_SEGMENT_BYTES=0
  export PYTHONPATH="${HOOK_SHIM_DIR}:${KVCM_DIR}:${PYTHONPATH:-}"

  : >"$SERVE_LOG"
  if [[ -n "$SERVE_CMD" ]]; then
    log_info "launching custom SERVE_CMD in ${DEEPINFER_DIR} (log=${SERVE_LOG})"
    (cd "$DEEPINFER_DIR" && nohup bash -c "exec ${SERVE_CMD}" >>"$SERVE_LOG" 2>&1 & echo $! >"$SERVE_PIDFILE")
  else
    serve_cmd=("$PYTHON_BIN" "$DEEPINFER_DIR/serve.py")
    if grep -q -- '--model-path' "$DEEPINFER_DIR/serve.py" 2>/dev/null; then
      serve_cmd+=(--model-path "$MODEL_PATH")
    elif grep -q -- '--model' "$DEEPINFER_DIR/serve.py" 2>/dev/null; then
      serve_cmd+=(--model "$MODEL_PATH")
    fi
    if grep -q -- '--port' "$DEEPINFER_DIR/serve.py" 2>/dev/null; then
      serve_cmd+=(--port "$SERVE_PORT")
    fi
    if [[ -n "$SERVE_EXTRA_ARGS" ]]; then
      # shellcheck disable=SC2206
      extra_arr=($SERVE_EXTRA_ARGS)
      serve_cmd+=("${extra_arr[@]}")
    fi
    log_info "launching 8-card serve.py: $(printf '%q ' "${serve_cmd[@]}") (log=${SERVE_LOG})"
    (cd "$DEEPINFER_DIR" && nohup "${serve_cmd[@]}" >>"$SERVE_LOG" 2>&1 & echo $! >"$SERVE_PIDFILE")
  fi

  wait_for_serve_ready "$SERVE_READY_TIMEOUT_SEC"
else
  log_info "=== Step 1 skipped (--skip-restart) ==="
fi

# ---------------------------------------------------------------------------
# Step 2: 4.5k / 10k / 16k x 3 trials streaming TTFT + exact recall benchmark
# ---------------------------------------------------------------------------
if [[ "$SKIP_BENCH" != "1" ]]; then
  log_info "=== Step 2: Running ${CONTEXT_SPECS} x ${TRIALS} trials TTFT & exact recall benchmark ==="
  "$PYTHON_BIN" -u - \
    "$DP_BASE_PORT" "$CONTEXT_SPECS" "$TRIALS" "$BENCH_MAX_TOKENS" \
    "$BLOCK_ADMIN_URL" "$SWA_ADMIN_URL" "$EVAL_LOG_DIR/bench_results.json" <<'PY'
import json
import secrets
import statistics
import sys
import time
import urllib.error
import urllib.request

dp_base = int(sys.argv[1])
specs_raw = sys.argv[2]
trials = int(sys.argv[3])
max_tokens = int(sys.argv[4])
block_admin_url = sys.argv[5]
swa_admin_url = sys.argv[6]
out_path = sys.argv[7]

tiers = []
for item in specs_raw.split(","):
    item = item.strip()
    if not item:
        continue
    label, segs = item.split(":", 1)
    tiers.append((label.strip(), int(segs.strip())))

dp_urls = {
    "DP0": f"http://127.0.0.1:{dp_base}",
    "DP1": f"http://127.0.0.1:{dp_base + 1}",
    "DP2": f"http://127.0.0.1:{dp_base + 2}",
}


def scrape_pool_counters(base_url: str) -> dict[str, int]:
    metrics_url = base_url.rstrip("/") + "/metrics"
    body = urllib.request.urlopen(metrics_url, timeout=5).read().decode("utf-8", errors="replace")
    exist_direct = 0.0
    exist_items = 0.0
    exist_batch = 0.0
    get_total = 0.0
    bput_total = 0.0
    put_total = 0.0
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        try:
            val = float(parts[-1])
        except ValueError:
            continue
        if name == "master_get_replica_list_requests_total":
            get_total = val
        elif name == "master_batch_put_end_items_total":
            bput_total = val
        elif name == "master_put_start_requests_total":
            put_total = val
        elif "exist" in name and "fail" not in name:
            if name.endswith("_requests_total") and "batch" not in name:
                exist_direct += val
            elif name.endswith("_items_total"):
                exist_items += val
            elif name.endswith("_requests_total"):
                exist_batch += val
    if exist_direct > 0:
        exist_val = exist_direct
    elif exist_items > 0:
        exist_val = exist_items
    else:
        exist_val = exist_batch
    return {
        "exist": int(round(exist_val)),
        "get": int(round(get_total)),
        "bput": int(round(bput_total)),
        "put": int(round(put_total)),
    }


def delta_counters(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {k: after[k] - before[k] for k in ("exist", "get", "bput", "put")}


def detect_model_name(base_url: str) -> str:
    try:
        with urllib.request.urlopen(f"{base_url}/v1/models", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            items = data.get("data") or []
            if items and isinstance(items[0], dict) and items[0].get("id"):
                return str(items[0]["id"])
    except Exception:
        pass
    return "DeepSeek-V4.1-Flash"


def build_prompt(trial_tag: str, n_segments: int, summary_code: str, budget_val: str) -> str:
    header = (
        f"Technical Dossier {trial_tag}.\n"
        f"OFFICIAL SUMMARY CODE: {summary_code}\n"
        f"APPROVED BUDGET USD: {budget_val}\n\n"
    )
    filler = []
    for idx in range(n_segments):
        filler.append(
            f"[Section {idx:03d} | Ref {trial_tag}] "
            "Ascend A5 dual-pool Mooncake KV cache keeps paged block KV and SWA window "
            "state in isolated Masters and memory segments so high-churn block writes "
            "never evict resident sliding-window checkpoints during long-context serving."
        )
    question = (
        "\n\nAnswer concisely in one line with the exact OFFICIAL SUMMARY CODE "
        "and APPROVED BUDGET USD from the dossier above."
    )
    return header + "\n".join(filler) + question


def stream_request(base_url: str, model_name: str, prompt: str) -> tuple[float, str]:
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": True,
    }
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    ttft_ms = None
    chunks: list[str] = []
    try:
        resp_ctx = urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        comp_payload = {
            "model": model_name,
            "prompt": prompt,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": True,
        }
        req = urllib.request.Request(
            f"{base_url}/v1/completions",
            data=json.dumps(comp_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        resp_ctx = urllib.request.urlopen(req, timeout=300)

    with resp_ctx as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                break
            try:
                evt = json.loads(body)
            except json.JSONDecodeError:
                continue
            choices = evt.get("choices") or []
            if not choices:
                continue
            c0 = choices[0]
            delta = c0.get("delta") or {}
            tok = delta.get("content")
            if tok is None:
                tok = delta.get("reasoning_content")
            if tok is None:
                tok = c0.get("text")
            if tok:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000.0
                chunks.append(str(tok))
    if ttft_ms is None:
        ttft_ms = (time.perf_counter() - t0) * 1000.0
    return ttft_ms, "".join(chunks)


model_name = detect_model_name(dp_urls["DP0"])
print(f"[deepinfer-eval] benchmarking model={model_name} on {dp_urls}", flush=True)

results = {"model": model_name, "tiers": {}}
total_checks = 0
passed_checks = 0

for label, n_segs in tiers:
    tier_records = []
    for t in range(1, trials + 1):
        tag = f"{label}-T{t}-{secrets.token_hex(4)}"
        code = f"SUM-{secrets.token_hex(3).upper()}"
        budget = f"${100000 + (secrets.randbelow(899999)):,}"
        prompt = build_prompt(tag, n_segs, code, budget)

        steps = [
            ("cold_dp0", "Cold(DP0)", dp_urls["DP0"]),
            ("hot_l2_dp1", "Hot-L2(DP1)", dp_urls["DP1"]),
            ("hot_l2_dp2", "Hot-L2(DP2)", dp_urls["DP2"]),
            ("hot_dp0", "Hot-DP0", dp_urls["DP0"]),
        ]
        rec = {"trial": t, "summary_code": code, "budget": budget}
        for name, disp, url in steps:
            blk_before = scrape_pool_counters(block_admin_url)
            swa_before = scrape_pool_counters(swa_admin_url)
            ttft_ms, text = stream_request(url, model_name, prompt)
            blk_after = scrape_pool_counters(block_admin_url)
            swa_after = scrape_pool_counters(swa_admin_url)
            blk_d = delta_counters(blk_before, blk_after)
            swa_d = delta_counters(swa_before, swa_after)
            ok = (code in text) and (budget in text or budget.replace(",", "") in text)
            total_checks += 1
            if ok:
                passed_checks += 1
            rec[name] = {
                "ttft_ms": round(ttft_ms, 1),
                "recall_ok": ok,
                "output": text.strip(),
                "block_delta": blk_d,
                "swa_delta": swa_d,
            }
            print(
                f"[bench {label} T{t} {disp}] ttft={ttft_ms:.1f}ms recall={ok} | "
                f"Blk(ex+{blk_d['exist']}, get+{blk_d['get']}, bput+{blk_d['bput']}, put+{blk_d['put']}) "
                f"SWA(ex+{swa_d['exist']}, get+{swa_d['get']}, bput+{swa_d['bput']}, put+{swa_d['put']})",
                flush=True,
            )
        tier_records.append(rec)
        trial_recall = sum(int(rec[k]["recall_ok"]) for k, _, _ in steps)
        print(
            f"[bench {label} T{t} SUMMARY] "
            f"Cold(DP0)={rec['cold_dp0']['ttft_ms']:.1f}ms "
            f"Hot-L2(DP1)={rec['hot_l2_dp1']['ttft_ms']:.1f}ms "
            f"Hot-L2(DP2)={rec['hot_l2_dp2']['ttft_ms']:.1f}ms "
            f"Hot-DP0={rec['hot_dp0']['ttft_ms']:.1f}ms "
            f"recall={trial_recall}/4",
            flush=True,
        )

    cold_med = statistics.median(r["cold_dp0"]["ttft_ms"] for r in tier_records)
    dp1_med = statistics.median(r["hot_l2_dp1"]["ttft_ms"] for r in tier_records)
    dp2_med = statistics.median(r["hot_l2_dp2"]["ttft_ms"] for r in tier_records)
    dp0_med = statistics.median(r["hot_dp0"]["ttft_ms"] for r in tier_records)
    results["tiers"][label] = {
        "segments": n_segs,
        "median_cold_ms": round(cold_med, 1),
        "median_hot_l2_dp1_ms": round(dp1_med, 1),
        "median_hot_l2_dp2_ms": round(dp2_med, 1),
        "median_hot_dp0_ms": round(dp0_med, 1),
        "trials": tier_records,
    }
    print(
        f"[bench {label} MEDIAN] Cold={cold_med:.1f}ms | "
        f"Hot-L2(DP1)={dp1_med:.1f}ms ({cold_med / dp1_med:.2f}x) | "
        f"Hot-L2(DP2)={dp2_med:.1f}ms ({cold_med / dp2_med:.2f}x) | "
        f"Hot-DP0={dp0_med:.1f}ms ({cold_med / dp0_med:.2f}x)",
        flush=True,
    )

results["recall_passed"] = passed_checks
results["recall_total"] = total_checks
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(results, fh, indent=2, ensure_ascii=False)

print(
    f"[deepinfer-eval] exact recall total: {passed_checks}/{total_checks} (saved to {out_path})",
    flush=True,
)
if passed_checks != total_checks:
    print("ERROR: exact recall check failed!", file=sys.stderr, flush=True)
    raise SystemExit(1)
PY
else
  log_info "=== Step 2 skipped (--skip-bench) ==="
fi

# ---------------------------------------------------------------------------
# Step 3: Verify `put_batch unavailable count == 0` & dual-pool Master metrics
# ---------------------------------------------------------------------------
log_info "=== Step 3: Verifying put_batch unavailable count == 0 & dual-pool Master metrics ==="
"$PYTHON_BIN" -u - "$SERVE_LOG" "$BLOCK_ADMIN_URL" "$SWA_ADMIN_URL" "$EVAL_LOG_DIR/metrics_after_bench.json" "$SKIP_BENCH" <<'PY'
import json
import os
import re
import sys
import urllib.request

serve_log, block_url, swa_url, out_path, skip_bench = sys.argv[1:6]

put_batch_unavail = 0
if os.path.isfile(serve_log):
    text = open(serve_log, encoding="utf-8", errors="replace").read()
    put_batch_unavail = len(re.findall(r"put_batch\s+unavailable", text, flags=re.IGNORECASE))

print(f"[metrics] put_batch unavailable count = {put_batch_unavail} (log={serve_log})", flush=True)
if put_batch_unavail != 0:
    print(
        f"ERROR: expected put_batch unavailable count == 0, got {put_batch_unavail}",
        file=sys.stderr,
        flush=True,
    )
    raise SystemExit(1)

METRIC_KEYS = (
    "master_key_count",
    "master_batch_put_start_requests_total",
    "master_batch_put_end_items_total",
    "master_put_start_requests_total",
    "master_get_replica_list_requests_total",
    "master_successful_evictions_total",
    "master_evicted_key_count",
    "master_evicted_size",
)


def scrape_metrics(base_url: str) -> dict[str, float]:
    metrics_url = base_url.rstrip("/") + "/metrics"
    body = urllib.request.urlopen(metrics_url, timeout=5).read().decode("utf-8", errors="replace")
    vals: dict[str, float] = {k: 0.0 for k in METRIC_KEYS}
    exist_direct = 0.0
    exist_items = 0.0
    exist_batch = 0.0
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        try:
            v = float(parts[-1])
        except ValueError:
            continue
        if name in vals:
            vals[name] = v
        elif "exist" in name and "fail" not in name:
            if name.endswith("_requests_total") and "batch" not in name:
                exist_direct += v
            elif name.endswith("_items_total"):
                exist_items += v
            elif name.endswith("_requests_total"):
                exist_batch += v
    if exist_direct > 0:
        vals["master_exist_requests_total"] = exist_direct
    elif exist_items > 0:
        vals["master_exist_requests_total"] = exist_items
    else:
        vals["master_exist_requests_total"] = exist_batch
    return vals


block_m = scrape_metrics(block_url)
swa_m = scrape_metrics(swa_url)
snapshot = {
    "put_batch_unavailable_count": put_batch_unavail,
    "block_master": block_m,
    "swa_master": swa_m,
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(snapshot, fh, indent=2)

print("[metrics] Block Master:", json.dumps(block_m), flush=True)
print("[metrics] SWA Master  :", json.dumps(swa_m), flush=True)

if skip_bench != "1":
    assert block_m["master_key_count"] > 0, f"expected Block master_key_count > 0, got {block_m}"
    assert block_m["master_batch_put_end_items_total"] > 0, f"expected Block batch_put_end_items > 0, got {block_m}"
    assert block_m["master_put_start_requests_total"] == 0, f"expected Block put_start == 0, got {block_m}"
    assert block_m["master_get_replica_list_requests_total"] > 0, f"expected Block get_replica_list > 0, got {block_m}"
    assert swa_m["master_key_count"] > 0, f"expected SWA master_key_count > 0, got {swa_m}"
    assert swa_m["master_batch_put_start_requests_total"] == 0, f"expected SWA batch_put_start == 0, got {swa_m}"
    assert swa_m["master_put_start_requests_total"] > 0, f"expected SWA put_start > 0, got {swa_m}"
    assert swa_m["master_get_replica_list_requests_total"] > 0, f"expected SWA get_replica_list > 0, got {swa_m}"

print(f"[metrics] dual-pool routing & zero-fallback checks PASSED (saved to {out_path})", flush=True)
PY

# ---------------------------------------------------------------------------
# Step 4: Real eviction isolation verification (>16 GiB flood into Block pool)
# ---------------------------------------------------------------------------
if [[ "$SKIP_EVICTION" != "1" ]]; then
  log_info "=== Step 4: Flooding ${EVICTION_TARGET_GIB} GiB into Block pool to verify eviction isolation ==="
  PYTHONPATH="${KVCM_DIR}:${PYTHONPATH:-}" "$PYTHON_BIN" -u - \
    "$HOST_IP" "$EVICTION_CLIENT_PORT" "$BLOCK_MASTER_ADDR" "$BLOCK_ADMIN_URL" "$SWA_ADMIN_URL" \
    "$PROTOCOL" "$DEVICE_NAME" "$EVICTION_TARGET_GIB" "$EVICTION_CHUNK_MIB" \
    "$EVICTION_LOCAL_BUF_MIB" "$EVICTION_ASCEND_DEVICE" "$EVAL_LOG_DIR/eviction_results.json" <<'PY'
import ctypes
import json
import math
import secrets
import sys
import time
import urllib.request

(
    host_ip,
    client_port_s,
    block_master,
    block_admin_url,
    swa_admin_url,
    protocol,
    device_name,
    target_gib_s,
    chunk_mib_s,
    local_buf_mib_s,
    ascend_dev_s,
    out_path,
) = sys.argv[1:13]

client_ep = f"{host_ip}:{int(client_port_s)}"
target_bytes = int(float(target_gib_s) * (1024 ** 3))
chunk_bytes = int(chunk_mib_s) * (1024 ** 2)
local_buf_bytes = max(int(local_buf_mib_s) * (1024 ** 2), chunk_bytes * 4)
ascend_dev = int(ascend_dev_s)
num_chunks = math.ceil(target_bytes / chunk_bytes)


def scrape_eviction_metrics(base_url: str) -> dict[str, float]:
    keys = (
        "master_key_count",
        "master_successful_evictions_total",
        "master_evicted_key_count",
        "master_evicted_size",
    )
    body = urllib.request.urlopen(f"{base_url.rstrip('/')}/metrics", timeout=5).read().decode("utf-8", errors="replace")
    vals = {k: 0.0 for k in keys}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        if name in vals:
            try:
                vals[name] = float(parts[-1])
            except ValueError:
                pass
    return vals


before_block = scrape_eviction_metrics(block_admin_url)
before_swa = scrape_eviction_metrics(swa_admin_url)
print("[evict] BEFORE block:", json.dumps(before_block), flush=True)
print("[evict] BEFORE swa  :", json.dumps(before_swa), flush=True)

# 1. Initialize NPU ACL context (prevents EE1001: ctx is NULL on mooncake-transfer-engine-npu)
try:
    import torch  # noqa: F401
    try:
        import torch_npu  # noqa: F401
    except Exception:
        pass
    npu = getattr(torch, "npu", None)
    if npu is not None and callable(getattr(npu, "set_device", None)):
        npu.set_device(ascend_dev)
        print(f"[evict] initialized NPU ACL context on npu:{ascend_dev}", flush=True)
except Exception as exc:
    print(f"[evict] note: torch.npu.set_device skipped ({exc})", flush=True)

# 2. Preload system OpenSSL 3 with RTLD_GLOBAL before importing mooncake.store
try:
    from kvcm.backends.mooncake.client import _preload_openssl_globally
    loaded_libs = _preload_openssl_globally()
except Exception:
    loaded_libs = []
    for lib_path in ("/usr/lib64/libcrypto.so.3", "/usr/lib64/libssl.so.3"):
        try:
            ctypes.CDLL(lib_path, mode=ctypes.RTLD_GLOBAL)
            loaded_libs.append(lib_path)
        except OSError:
            pass
print(f"[evict] OpenSSL RTLD_GLOBAL preloaded: {loaded_libs}", flush=True)

from mooncake.store import MooncakeDistributedStore

store = MooncakeDistributedStore()
rc = store.setup(
    client_ep,
    "P2PHANDSHAKE",
    0,
    local_buf_bytes,
    protocol,
    device_name,
    block_master,
)
if isinstance(rc, int) and rc != 0:
    raise RuntimeError(f"MooncakeDistributedStore.setup failed rc={rc}")

buf = (ctypes.c_ubyte * chunk_bytes)()
ctypes.memset(buf, 0x5A, chunk_bytes)
ptr = ctypes.addressof(buf)
reg_rc = store.register_buffer(ptr, chunk_bytes)
if isinstance(reg_rc, int) and reg_rc != 0:
    store.close()
    raise RuntimeError(f"register_buffer failed rc={reg_rc}")

run_id = secrets.token_hex(4)
t0 = time.perf_counter()
written_chunks = 0
try:
    for idx in range(num_chunks):
        key = f"eval_a5_evict_{run_id}_{idx:06d}.kv"
        put_rc = store.put_from(key, ptr, chunk_bytes)
        if isinstance(put_rc, int) and put_rc != 0:
            raise RuntimeError(f"put_from failed at chunk {idx}/{num_chunks} rc={put_rc}")
        written_chunks += 1
        if written_chunks % 512 == 0 or written_chunks == num_chunks:
            elapsed = time.perf_counter() - t0
            gib = (written_chunks * chunk_bytes) / (1024 ** 3)
            rate = gib / max(elapsed, 1e-6)
            print(
                f"[evict] progress: {gib:.2f} GiB ({written_chunks}/{num_chunks}) in {elapsed:.2f}s ({rate:.2f} GiB/s)",
                flush=True,
            )
finally:
    try:
        store.unregister_buffer(ptr)
    except Exception:
        pass
    try:
        store.close()
    except Exception:
        pass

elapsed_total = time.perf_counter() - t0
total_gib = (written_chunks * chunk_bytes) / (1024 ** 3)
after_block = scrape_eviction_metrics(block_admin_url)
after_swa = scrape_eviction_metrics(swa_admin_url)

print("[evict] AFTER  block:", json.dumps(after_block), flush=True)
print("[evict] AFTER  swa  :", json.dumps(after_swa), flush=True)

summary = {
    "written_gib": round(total_gib, 3),
    "written_chunks": written_chunks,
    "chunk_mib": int(chunk_mib_s),
    "elapsed_sec": round(elapsed_total, 2),
    "throughput_gib_s": round(total_gib / max(elapsed_total, 1e-6), 3),
    "before": {"block": before_block, "swa": before_swa},
    "after": {"block": after_block, "swa": after_swa},
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(summary, fh, indent=2)

block_evicted_keys = after_block["master_evicted_key_count"]
swa_evicted_keys = after_swa["master_evicted_key_count"]
swa_key_delta = after_swa["master_key_count"] - before_swa["master_key_count"]

assert block_evicted_keys > 0, f"expected Block master_evicted_key_count > 0, got {after_block}"
assert swa_evicted_keys == 0, f"expected SWA master_evicted_key_count == 0, got {after_swa}"
assert swa_key_delta == 0, f"expected SWA master_key_count delta == 0, got delta={swa_key_delta} (before={before_swa}, after={after_swa})"

evicted_gib = after_block["master_evicted_size"] / (1024 ** 3)
swa_final_keys = int(after_swa["master_key_count"])
print(
    f"[evict] ISOLATION PASSED: Block evicted_keys={int(block_evicted_keys)} "
    f"({evicted_gib:.2f} GiB), SWA evicted_keys=0, SWA key_count={swa_final_keys} (delta=0)",
    flush=True,
)
PY
else
  log_info "=== Step 4 skipped (--skip-eviction) ==="
fi

log_info "=== Ascend A5 Phase 3 Evaluation COMPLETED cleanly (artifacts in ${EVAL_LOG_DIR}) ==="
