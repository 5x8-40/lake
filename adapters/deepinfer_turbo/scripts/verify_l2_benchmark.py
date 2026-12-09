#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Reusable 8-card L2 TTFT & factual recall benchmark for DeepInfer-turbo.

Exercises the native DeepInfer-turbo token-contract API (``POST /v1/chat/completions``
with ``protocol_version: 1``, ``prompt_token_ids``, and ``sampling``), bypasses any
ambient HTTP/HTTPS proxy via ``ProxyHandler({})``, and verifies:
  1. Official Prometheus TTFT (``time_to_first_token_seconds_sum``) across:
     - Cold prefill on ``--cold-port`` (e.g. DP0)
     - Cross-rank Hot-L2 hit on ``--hot-port`` (e.g. DP2)
     - Local HBM Hot-L1 hit on ``--hot-port`` (second request on same rank)
  2. Prefix cache hit tokens (``prefix_cache_hit_tokens_total``)
  3. Zero duplicate L2 puts on Block & SWA masters (``master_put_start_total``)
  4. Unambiguous factual recall parity: places ONLY a single unique secret code
     (``Secret code: <code>.``) at token 0 without any conflicting run-tag prefix.
  5. Optional ``DirectHbmTransportAdapter`` log audit (``mem type:device``).

Zero hardcoded internal IPs, hostnames, or credentials.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_LENGTHS = "4608,10240,16384,32768,98304"

_PROM_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|NaN|[+-]?Inf)$"
)

_FILLER_UNIT = (
    "In distributed large language model inference, disaggregated KV cache storage "
    "separates state retention from stateless compute workers across memory tiers. "
)
_RECALL_SUFFIX = (
    "\nQuestion: What is the exact secret code stated at the very beginning of this "
    "document? Reply with the exact secret code only.\nSecret code:"
)


@dataclass
class LengthResult:
    target_tokens: int
    actual_tokens: int
    secret_code: str
    cold_ttft_ms: float | None
    hot_l2_ttft_ms: float | None
    hot_l1_ttft_ms: float | None
    l2_overhead_ms: float | None
    speedup_cold_over_l2: float | None
    hot_l2_hit_tokens: int
    hot_l1_hit_tokens: int
    block_dup_puts: int
    swa_dup_puts: int
    cold_recall_ok: bool
    hot_l2_recall_ok: bool
    hot_l1_recall_ok: bool
    cold_output_preview: str
    hot_l2_output_preview: str
    hot_l1_output_preview: str


def build_no_proxy_opener() -> urllib.request.OpenerDirector:
    """Return a ``urllib`` opener that strictly ignores ambient HTTP/HTTPS proxies."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_prometheus_metrics(text: str) -> dict[str, float]:
    """Parse Prometheus text exposition into aggregated ``metric_name -> float`` sums."""
    totals: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        name, val_str = m.group(1), m.group(2)
        try:
            val = float(val_str)
        except ValueError:
            continue
        if val != val:  # NaN guard
            continue
        totals[name] = totals.get(name, 0.0) + val
    return totals


def get_metric_value(metrics: Mapping[str, float], suffix_or_name: str) -> float:
    """Lookup an exact Prometheus metric name or unique suffix match (default 0.0)."""
    if suffix_or_name in metrics:
        return float(metrics[suffix_or_name])
    total = 0.0
    found = False
    for name, val in metrics.items():
        if name.endswith(suffix_or_name):
            total += float(val)
            found = True
    return total if found else 0.0


def compute_ttft_delta_ms(
    before: Mapping[str, float],
    after: Mapping[str, float],
) -> float | None:
    """Compute per-request TTFT in milliseconds from official Prometheus counters."""
    sum_delta = get_metric_value(after, "time_to_first_token_seconds_sum") - get_metric_value(
        before, "time_to_first_token_seconds_sum"
    )
    if sum_delta <= 0.0:
        return None
    count_delta = get_metric_value(after, "time_to_first_token_seconds_count") - get_metric_value(
        before, "time_to_first_token_seconds_count"
    )
    if count_delta >= 1.0:
        return (sum_delta / count_delta) * 1000.0
    return sum_delta * 1000.0


def build_recall_prompt_text(secret_code: str, filler_repeats: int = 1) -> str:
    """Construct an unambiguous recall prompt starting directly at token 0 with the secret code.

    Intentionally omits any separate ``Run <tag>.`` prefix so only a single unique
    secret code appears at the start of the prompt.
    """
    if not secret_code or not secret_code.strip():
        raise ValueError("secret_code must be non-empty")
    repeats = max(0, int(filler_repeats))
    body = _FILLER_UNIT * repeats
    return f"Secret code: {secret_code}.\n{body}{_RECALL_SUFFIX}"


def build_recall_prompt_ids(
    target_tokens: int,
    secret_code: str,
    tokenizer: Any | None = None,
) -> list[int]:
    """Build exact-length ``prompt_token_ids`` with ``Secret code: <code>.`` at token 0."""
    if target_tokens < 32:
        raise ValueError(f"target_tokens must be >= 32, got {target_tokens}")

    if tokenizer is None:
        # Deterministic pure-CPU fallback when no HF tokenizer is supplied.
        prefix_ids = [101] + [1000 + b for b in f"Secret code: {secret_code}.\n".encode("utf-8")]
        suffix_ids = [2000 + b for b in _RECALL_SUFFIX.encode("utf-8")]
        if len(prefix_ids) + len(suffix_ids) >= target_tokens:
            return (prefix_ids + suffix_ids)[:target_tokens]
        pad_len = target_tokens - len(prefix_ids) - len(suffix_ids)
        filler_ids = [3000 + (i % 97) for i in range(pad_len)]
        return prefix_ids + filler_ids + suffix_ids

    def _encode(s: str, *, add_special_tokens: bool = False) -> list[int]:
        try:
            ids = tokenizer.encode(s, add_special_tokens=add_special_tokens)
        except TypeError:
            ids = tokenizer.encode(s)
        return [int(x) for x in ids]

    prefix_ids = _encode(f"Secret code: {secret_code}.\n", add_special_tokens=True)
    suffix_ids = _encode(_RECALL_SUFFIX, add_special_tokens=False)
    unit_ids = _encode(_FILLER_UNIT, add_special_tokens=False)
    if not unit_ids:
        raise RuntimeError("tokenizer produced empty filler tokens")

    needed_filler = target_tokens - len(prefix_ids) - len(suffix_ids)
    if needed_filler < 0:
        raise ValueError(
            f"target_tokens={target_tokens} is too small for prefix({len(prefix_ids)}) + suffix({len(suffix_ids)})"
        )
    reps = (needed_filler // len(unit_ids)) + 1
    filler_ids = (unit_ids * reps)[:needed_filler]
    return prefix_ids + filler_ids + suffix_ids


def build_chat_completion_payload(
    *,
    request_id: str,
    model: str,
    prompt_token_ids: Sequence[int],
    max_tokens: int = 32,
) -> dict[str, Any]:
    """Build the verified DeepInfer-turbo native token-contract request payload."""
    return {
        "request_id": request_id,
        "protocol_version": 1,
        "model": model,
        "prompt_token_ids": [int(t) for t in prompt_token_ids],
        "sampling": {
            "max_tokens": int(max_tokens),
            "temperature": 0.0,
        },
        "stream": False,
    }


def extract_output_text(resp: Mapping[str, Any], tokenizer: Any | None = None) -> str:
    """Extract generated text from native DeepInfer-turbo or OpenAI-shaped responses."""
    for key in ("output_text", "text"):
        val = resp.get(key)
        if isinstance(val, str) and val:
            return val

    choices = resp.get("choices")
    if isinstance(choices, Sequence) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg = first.get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                return msg["content"]
            if isinstance(first.get("text"), str):
                return first["text"]

    out_ids = resp.get("output_token_ids")
    if isinstance(out_ids, Sequence) and out_ids and tokenizer is not None:
        decode = getattr(tokenizer, "decode", None)
        if callable(decode):
            return str(decode([int(t) for t in out_ids], skip_special_tokens=True))
    return ""


def check_secret_recall(output_text: str, secret_code: str) -> bool:
    """Return True if the exact *secret_code* appears in *output_text*."""
    return bool(secret_code) and (secret_code in (output_text or ""))


def inspect_direct_hbm_log(log_text: str) -> dict[str, Any]:
    """Audit a serve/worker log for DirectHbmTransportAdapter ``mem type:device`` registrations."""
    device_lines = [line.strip() for line in log_text.splitlines() if "mem type:device" in line]
    host_lines = [line.strip() for line in log_text.splitlines() if "mem type:host" in line]
    return {
        "device_registrations": len(device_lines),
        "host_registrations": len(host_lines),
        "direct_hbm_verified": len(device_lines) > 0,
    }


def fetch_metrics(
    opener: urllib.request.OpenerDirector,
    host: str,
    port: int,
    *,
    timeout_sec: float = 10.0,
) -> dict[str, float]:
    url = f"http://{host}:{port}/metrics"
    req = urllib.request.Request(url, method="GET")
    with opener.open(req, timeout=timeout_sec) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return parse_prometheus_metrics(body)


def post_completion(
    opener: urllib.request.OpenerDirector,
    host: str,
    port: int,
    payload: Mapping[str, Any],
    *,
    timeout_sec: float = 300.0,
) -> tuple[dict[str, Any], float]:
    url = f"http://{host}:{port}/v1/chat/completions"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with opener.open(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return json.loads(raw), elapsed_ms


def _load_tokenizer(model_path: str) -> Any | None:
    if not model_path:
        return None
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)


def run_benchmark(args: argparse.Namespace) -> list[LengthResult]:
    opener = build_no_proxy_opener()
    tokenizer = _load_tokenizer(args.model_path)
    lengths = [int(x.strip()) for x in args.lengths.split(",") if x.strip()]
    results: list[LengthResult] = []

    for target_len in lengths:
        secret_code = f"KV-{secrets.token_hex(4).upper()}"
        prompt_ids = build_recall_prompt_ids(target_len, secret_code, tokenizer=tokenizer)

        # 1. Cold prefill on cold_port (e.g. DP0)
        cold_before = fetch_metrics(opener, args.host, args.cold_port)
        cold_payload = build_chat_completion_payload(
            request_id=f"bench-cold-{target_len}-{secret_code}",
            model=args.served_model,
            prompt_token_ids=prompt_ids,
            max_tokens=args.max_tokens,
        )
        cold_resp, _ = post_completion(
            opener, args.host, args.cold_port, cold_payload, timeout_sec=args.timeout_sec
        )
        cold_after = fetch_metrics(opener, args.host, args.cold_port)
        cold_ttft_ms = compute_ttft_delta_ms(cold_before, cold_after)
        cold_text = extract_output_text(cold_resp, tokenizer=tokenizer)

        if args.sleep_sec > 0:
            time.sleep(args.sleep_sec)

        # 2. Cross-rank Hot-L2 probe on hot_port (e.g. DP2)
        blk_before = fetch_metrics(opener, args.host, args.block_metrics_port)
        swa_before = fetch_metrics(opener, args.host, args.swa_metrics_port)
        hot_before = fetch_metrics(opener, args.host, args.hot_port)
        hot_l2_payload = build_chat_completion_payload(
            request_id=f"bench-hot-l2-{target_len}-{secret_code}",
            model=args.served_model,
            prompt_token_ids=prompt_ids,
            max_tokens=args.max_tokens,
        )
        hot_l2_resp, _ = post_completion(
            opener, args.host, args.hot_port, hot_l2_payload, timeout_sec=args.timeout_sec
        )
        hot_after_l2 = fetch_metrics(opener, args.host, args.hot_port)
        blk_after = fetch_metrics(opener, args.host, args.block_metrics_port)
        swa_after = fetch_metrics(opener, args.host, args.swa_metrics_port)

        hot_l2_ttft_ms = compute_ttft_delta_ms(hot_before, hot_after_l2)
        hot_l2_text = extract_output_text(hot_l2_resp, tokenizer=tokenizer)
        hot_l2_hits = int(
            round(
                get_metric_value(hot_after_l2, "prefix_cache_hit_tokens_total")
                - get_metric_value(hot_before, "prefix_cache_hit_tokens_total")
            )
        )
        block_dup_puts = int(
            round(
                get_metric_value(blk_after, "master_put_start_total")
                - get_metric_value(blk_before, "master_put_start_total")
            )
        )
        swa_dup_puts = int(
            round(
                get_metric_value(swa_after, "master_put_start_total")
                - get_metric_value(swa_before, "master_put_start_total")
            )
        )

        # 3. Local HBM Hot-L1 probe on hot_port (second hit on same rank)
        hot_l1_payload = build_chat_completion_payload(
            request_id=f"bench-hot-l1-{target_len}-{secret_code}",
            model=args.served_model,
            prompt_token_ids=prompt_ids,
            max_tokens=args.max_tokens,
        )
        hot_l1_resp, _ = post_completion(
            opener, args.host, args.hot_port, hot_l1_payload, timeout_sec=args.timeout_sec
        )
        hot_after_l1 = fetch_metrics(opener, args.host, args.hot_port)
        hot_l1_ttft_ms = compute_ttft_delta_ms(hot_after_l2, hot_after_l1)
        hot_l1_text = extract_output_text(hot_l1_resp, tokenizer=tokenizer)
        hot_l1_hits = int(
            round(
                get_metric_value(hot_after_l1, "prefix_cache_hit_tokens_total")
                - get_metric_value(hot_after_l2, "prefix_cache_hit_tokens_total")
            )
        )

        l2_ovhd = (
            (hot_l2_ttft_ms - hot_l1_ttft_ms)
            if (hot_l2_ttft_ms is not None and hot_l1_ttft_ms is not None)
            else None
        )
        speedup = (
            (cold_ttft_ms / hot_l2_ttft_ms)
            if (cold_ttft_ms is not None and hot_l2_ttft_ms and hot_l2_ttft_ms > 0)
            else None
        )

        results.append(
            LengthResult(
                target_tokens=target_len,
                actual_tokens=len(prompt_ids),
                secret_code=secret_code,
                cold_ttft_ms=cold_ttft_ms,
                hot_l2_ttft_ms=hot_l2_ttft_ms,
                hot_l1_ttft_ms=hot_l1_ttft_ms,
                l2_overhead_ms=l2_ovhd,
                speedup_cold_over_l2=speedup,
                hot_l2_hit_tokens=hot_l2_hits,
                hot_l1_hit_tokens=hot_l1_hits,
                block_dup_puts=block_dup_puts,
                swa_dup_puts=swa_dup_puts,
                cold_recall_ok=check_secret_recall(cold_text, secret_code),
                hot_l2_recall_ok=check_secret_recall(hot_l2_text, secret_code),
                hot_l1_recall_ok=check_secret_recall(hot_l1_text, secret_code),
                cold_output_preview=cold_text[:80],
                hot_l2_output_preview=hot_l2_text[:80],
                hot_l1_output_preview=hot_l1_text[:80],
            )
        )
    return results


def _fmt_ms(val: float | None) -> str:
    return f"{val:.1f}" if val is not None else "n/a"


def format_results_table(results: Sequence[LengthResult]) -> str:
    header = (
        f"{'Tokens':>8} | {'Cold(ms)':>9} | {'Hot-L2(ms)':>10} | {'Hot-L1(ms)':>10} | "
        f"{'L2 Ovhd':>8} | {'Speedup':>7} | {'L2 Hit':>7} | {'Dup(B/S)':>8} | {'Recall(C/L2/L1)':>15}"
    )
    sep = "-" * len(header)
    lines = [header, sep]
    for r in results:
        sp = f"{r.speedup_cold_over_l2:.2f}x" if r.speedup_cold_over_l2 is not None else "n/a"
        rec = (
            f"{'OK' if r.cold_recall_ok else 'FAIL'}/"
            f"{'OK' if r.hot_l2_recall_ok else 'FAIL'}/"
            f"{'OK' if r.hot_l1_recall_ok else 'FAIL'}"
        )
        lines.append(
            f"{r.actual_tokens:>8} | {_fmt_ms(r.cold_ttft_ms):>9} | "
            f"{_fmt_ms(r.hot_l2_ttft_ms):>10} | {_fmt_ms(r.hot_l1_ttft_ms):>10} | "
            f"{_fmt_ms(r.l2_overhead_ms):>8} | {sp:>7} | {r.hot_l2_hit_tokens:>7} | "
            f"{r.block_dup_puts}/{r.swa_dup_puts:>5} | {rec:>15}"
        )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Verify DeepInfer-turbo cross-rank L2 TTFT, hit tokens, zero dup puts, and factual recall."
    )
    p.add_argument("--host", default="127.0.0.1", help="Target host IP (default: 127.0.0.1)")
    p.add_argument("--cold-port", type=int, default=8000, help="Cold prefill rank HTTP port (default: 8000)")
    p.add_argument("--hot-port", type=int, default=8002, help="Cross-rank hot L2/L1 HTTP port (default: 8002)")
    p.add_argument("--block-metrics-port", type=int, default=9103, help="Block master Prometheus port (default: 9103)")
    p.add_argument("--swa-metrics-port", type=int, default=9203, help="SWA master Prometheus port (default: 9203)")
    p.add_argument("--model-path", default="", help="Optional local HF model/tokenizer directory")
    p.add_argument("--served-model", default="DeepSeek-V4.1-Flash", help="Served model name in request payload")
    p.add_argument("--lengths", default=DEFAULT_LENGTHS, help=f"Comma-separated prompt token lengths (default: {DEFAULT_LENGTHS})")
    p.add_argument("--sleep-sec", type=float, default=3.0, help="Sleep seconds after cold prefill for async L2 store (default: 3.0)")
    p.add_argument("--max-tokens", type=int, default=32, help="Max generation tokens per probe (default: 32)")
    p.add_argument("--timeout-sec", type=float, default=300.0, help="Per-request HTTP timeout in seconds (default: 300.0)")
    p.add_argument("--direct-hbm-log", default="", help="Optional path to serve/worker log to audit mem type:device registrations")
    p.add_argument("--json-out", default="", help="Optional output path to write JSON benchmark report")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    results = run_benchmark(args)
    print(format_results_table(results))

    direct_hbm_summary: dict[str, Any] | None = None
    if args.direct_hbm_log:
        log_path = Path(args.direct_hbm_log)
        if log_path.is_file():
            direct_hbm_summary = inspect_direct_hbm_log(
                log_path.read_text(encoding="utf-8", errors="replace")
            )
            print(f"[INFO] DirectHBM log audit: {json.dumps(direct_hbm_summary)}")
        else:
            print(f"[WARN] --direct-hbm-log path not found: {log_path}", file=sys.stderr)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "served_model": args.served_model,
            "cold_port": args.cold_port,
            "hot_port": args.hot_port,
            "results": [asdict(r) for r in results],
            "direct_hbm_audit": direct_hbm_summary,
        }
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    all_recall_ok = all(r.cold_recall_ok and r.hot_l2_recall_ok and r.hot_l1_recall_ok for r in results)
    return 0 if all_recall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
