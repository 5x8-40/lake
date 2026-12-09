# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for verify_l2_benchmark.py helpers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cpu

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "verify_l2_benchmark.py"
)


def _load_bench_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_l2_benchmark", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_l2_benchmark"] = mod
    spec.loader.exec_module(mod)
    return mod


bench = _load_bench_module()


def test_prometheus_metrics_parsing_and_ttft_delta() -> None:
    before_text = """
# HELP time_to_first_token_seconds TTFT histogram
# TYPE time_to_first_token_seconds histogram
deepinfer_time_to_first_token_seconds_sum{model="DeepSeek-V4.1-Flash"} 10.500
deepinfer_time_to_first_token_seconds_count{model="DeepSeek-V4.1-Flash"} 5
deepinfer_prefix_cache_hit_tokens_total{model="DeepSeek-V4.1-Flash"} 32768
master_put_start_total{pool="block"} 768
"""
    after_text = """
deepinfer_time_to_first_token_seconds_sum{model="DeepSeek-V4.1-Flash"} 11.7811
deepinfer_time_to_first_token_seconds_count{model="DeepSeek-V4.1-Flash"} 6
deepinfer_prefix_cache_hit_tokens_total{model="DeepSeek-V4.1-Flash"} 131072
master_put_start_total{pool="block"} 768
"""
    before = bench.parse_prometheus_metrics(before_text)
    after = bench.parse_prometheus_metrics(after_text)

    ttft_ms = bench.compute_ttft_delta_ms(before, after)
    assert ttft_ms == pytest.approx(1281.1, abs=1e-3)
    hit_delta = bench.get_metric_value(after, "prefix_cache_hit_tokens_total") - bench.get_metric_value(
        before, "prefix_cache_hit_tokens_total"
    )
    assert int(round(hit_delta)) == 98304
    dup_puts = bench.get_metric_value(after, "master_put_start_total") - bench.get_metric_value(
        before, "master_put_start_total"
    )
    assert int(round(dup_puts)) == 0

    # Zero delta returns None cleanly.
    assert bench.compute_ttft_delta_ms(before, before) is None


def test_prompt_construction_unambiguous_secret_code_and_exact_length() -> None:
    code = "KV-A1B2C3D4"
    text = bench.build_recall_prompt_text(code, filler_repeats=2)
    assert text.startswith(f"Secret code: {code}.")
    assert "Run " not in text

    # Pure-CPU fallback (tokenizer=None) hits exact target_tokens.
    ids_fallback = bench.build_recall_prompt_ids(512, code, tokenizer=None)
    assert len(ids_fallback) == 512

    # Mock HF tokenizer hits exact target_tokens with secret code at token 0.
    class FakeTokenizer:
        def encode(self, s: str, add_special_tokens: bool = False) -> list[int]:
            base = [1] if add_special_tokens else []
            return base + [ord(c) + 10 for c in s]

        def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
            return "".join(chr(i - 10) for i in ids if i >= 10)

    tok = FakeTokenizer()
    ids_tok = bench.build_recall_prompt_ids(4608, code, tokenizer=tok)
    assert len(ids_tok) == 4608
    decoded_head = tok.decode(ids_tok[:40])
    assert decoded_head.startswith(f"Secret code: {code}.")
    assert "Run " not in decoded_head


def test_payload_and_response_extraction_and_direct_hbm_audit() -> None:
    payload = bench.build_chat_completion_payload(
        request_id="req-96k",
        model="DeepSeek-V4.1-Flash",
        prompt_token_ids=[1, 2, 3],
        max_tokens=16,
    )
    assert payload == {
        "request_id": "req-96k",
        "protocol_version": 1,
        "model": "DeepSeek-V4.1-Flash",
        "prompt_token_ids": [1, 2, 3],
        "sampling": {"max_tokens": 16, "temperature": 0.0},
        "stream": False,
    }

    assert bench.extract_output_text({"output_text": "KV-DEADBEEF"}) == "KV-DEADBEEF"
    assert bench.extract_output_text({"text": "KV-CAFEBABE"}) == "KV-CAFEBABE"
    assert (
        bench.extract_output_text(
            {"choices": [{"message": {"content": "Secret is KV-12345678"}}]}
        )
        == "Secret is KV-12345678"
    )

    class Tok:
        def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
            return "KV-99887766"

    assert bench.extract_output_text({"output_token_ids": [10, 20]}, tokenizer=Tok()) == "KV-99887766"
    assert bench.check_secret_recall("The code is KV-99887766.", "KV-99887766") is True
    assert bench.check_secret_recall("Wrong code KV-00000000.", "KV-99887766") is False

    audit = bench.inspect_direct_hbm_log(
        "registerLocalMemory addr=0x10000000 size=23590000000 mem type:device\n"
        "registerLocalMemory addr=0x20000000 size=297271296 mem type:device\n"
    )
    assert audit == {
        "device_registrations": 2,
        "host_registrations": 0,
        "direct_hbm_verified": True,
    }

    opener = bench.build_no_proxy_opener()
    assert opener is not None
