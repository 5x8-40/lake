# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for apply_to_deepinfer_turbo.py, all 4 patches, and scripts."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import types
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

import pytest

import apply_to_deepinfer_turbo as installer
from deepinfer_turbo.kv_cache.l2_cascade import KVSTORE_GRAIN, compute_chained_digests

pytestmark = pytest.mark.cpu

_ADAPTER_ROOT = Path(__file__).resolve().parents[1]
_OVERLAY_DIR = _ADAPTER_ROOT / "overlay"
_PATCHES_DIR = _ADAPTER_ROOT / "patches"
_SCRIPTS_DIR = _ADAPTER_ROOT / "scripts"


def _make_probe4_env_check_content() -> str:
    """Build an env_check.py matching Probe 4 lines 315-327 at exact line numbers."""
    prefix = "".join(f"# pad line {i}\n" for i in range(1, 315))
    body = (
        "def check_transfer_engine(cfg: ServeConfig) -> str | None:\n"
        '    """P/D 形态要求 Mooncake 传输引擎可导入（混部单实例跳过，4.2.3 传输引擎行）。"""\n'
        "    if not cfg.is_pd and not cfg.kv_pool:\n"
        "        return None\n"
        "    import importlib\n"
        "\n"
        "    try:\n"
        '        importlib.import_module("mooncake.engine")\n'
        "    except Exception as exc:  # noqa: BLE001 - 缺件统一转成 EnvCheckError\n"
        '        raise EnvCheckError(f"role={cfg.role} requires the Mooncake transfer engine but \'import mooncake.engine\' failed: {exc}") from exc\n'
        '    return "mooncake.engine"\n'
        "\n"
        "\n"
        "def assert_engine_modules_not_imported() -> None:\n"
        "    pass\n"
    )
    return prefix + body


def _make_probe45_serve_content() -> str:
    """Build a serve.py matching verbatim Probe 4 & Probe 5 lines at exact line numbers."""
    lines: list[str] = [f"# pad line {i}\n" for i in range(1, 237)]

    # Exact lines 237-292 from Probe 5
    lines.extend(
        [
            "def resolve_kv_role(config: dict[str, Any], role: str) -> dict[str, Any]:\n",
            '    """``kv_role`` 由 ``--role`` 推导（P→kv_producer / D→kv_consumer）；显式给出时必须一致。"""\n',
            "    expected = ROLE_TO_KV_ROLE[role]\n",
            '    given = config.get("kv_role")\n',
            "    if given is None:\n",
            '        return dict(config) if expected is None else {**config, "kv_role": expected}\n',
            "    if expected is not None and given != expected:\n",
            '        raise ConfigError(f"--kv-transfer-config kv_role ({given}) conflicts with --role {role} (expected {expected})")\n',
            "    return dict(config)\n",
            "\n",
            "\n",
            "def fill_derived_kv_fields(cfg: ServeConfig) -> dict[str, Any]:\n",
            '    """补全可从实例参数派生的字段，用户只需写 ``kv_connector`` 与 connector 私有 key。"""\n',
            "    config = dict(cfg.kv_transfer_config)\n",
            '    raw_extra = config.get("kv_connector_extra_config")\n',
            "    if raw_extra is None:\n",
            "        extra: dict[str, Any] = {}\n",
            "    elif isinstance(raw_extra, dict):\n",
            "        extra = dict(raw_extra)\n",
            "    else:\n",
            '        raise ConfigError("--kv-transfer-config: kv_connector_extra_config must be an object")\n',
            "    # 本实例自己能算出来的字段\n",
            '    extra.setdefault("proxy_ip", cfg.router_ip)\n',
            '    extra.setdefault("proxy_ping_port", cfg.router_ping_port)\n',
            '    extra.setdefault("http_port", cfg.port)\n',
            '    extra.setdefault("handshake_port", cfg.handshake_port)\n',
            '    extra.setdefault("notify_port", cfg.notify_port)\n',
            '    extra.setdefault("use_ascend_direct", True)\n',
            "    # prefill/decode 由用户在 JSON 里给出（布局无独立参数），这里不补\n",
            '    config["kv_connector_extra_config"] = extra\n',
            "    return config\n",
            "\n",
            "\n",
            "def pd_layout_from_kv_config(config: dict[str, Any]) -> dict[str, dict[str, int]] | None:\n",
            '    """从 kv-transfer-config 的 prefill/decode 读布局（布局只在这里定义，无独立参数）。"""\n',
            '    extra = config.get("kv_connector_extra_config")\n',
            "    if not isinstance(extra, dict):\n",
            "        return None\n",
            "    layout: dict[str, dict[str, int]] = {}\n",
            '    for side in ("prefill", "decode"):\n',
            "        entry = extra.get(side)\n",
            '        if not isinstance(entry, dict) or "dp_size" not in entry or "tp_size" not in entry:\n',
            "            return None\n",
            "        try:\n",
            '            dp_size = entry["dp_size"]\n',
            '            tp_size = entry["tp_size"]\n',
            "            if isinstance(dp_size, bool) or isinstance(tp_size, bool):\n",
            '                raise ValueError("boolean is not an integer")\n',
            "            if isinstance(dp_size, float) and not dp_size.is_integer():\n",
            '                raise ValueError("dp_size must be an integer")\n',
            "            if isinstance(tp_size, float) and not tp_size.is_integer():\n",
            '                raise ValueError("tp_size must be an integer")\n',
            '            layout[side] = {"dp_size": int(dp_size), "tp_size": int(tp_size)}\n',
            "        except (TypeError, ValueError) as exc:\n",
            '            raise ConfigError(f"--kv-transfer-config: invalid {side}.dp_size/tp_size") from exc\n',
            "    return layout\n",
        ]
    )

    assert len(lines) == 292
    lines.extend(f"# pad line {i}\n" for i in range(293, 496))

    # Wrapper around exact lines 499-558 from Probe 4
    lines.extend(
        [
            "def parse_serve_snippet(args: Any) -> ServeConfig:\n",
            "    model = args.model\n",
            "    # --kv-transfer-config：池化开关写在 kv_connector 里；kv_role 由 --role 推导\n",
            "    kv_transfer_config = parse_kv_transfer_config(args.kv_transfer_config)\n",
            "    if kv_transfer_config is not None and not kv_transfer_config:\n",
            '        kv_transfer_config = None  # 空对象等价于没给（P/D 由校验层报"必须提供"）\n',
            '    if kv_transfer_config is not None and args.role == "N":\n',
            '        raise ConfigError("--kv-transfer-config requires role=P or role=D (role=N has no KV hand-off)")\n',
            "    if kv_transfer_config is not None:\n",
            "        kv_transfer_config = resolve_kv_role(kv_transfer_config, args.role)\n",
            "\n",
            "    # 布局只由 kv-transfer-config 定义（P/D 必填，N 无 KV 交接）\n",
            "    pd_layout = pd_layout_from_kv_config(kv_transfer_config) if kv_transfer_config else None\n",
            "\n",
            "    cfg = ServeConfig(\n",
            "        model=model,\n",
            "        role=args.role,\n",
            "        data_parallel_size=args.data_parallel_size,\n",
            "        context_parallel_size=args.context_parallel_size,\n",
            "        port=args.port,\n",
            "        router_ip=args.router_ip,\n",
            "        router_ping_port=args.router_ping_port,\n",
            "        handshake_port=args.handshake_port,\n",
            "        notify_port=args.notify_port,\n",
            "        pd_layout=pd_layout,\n",
            "        kv_transfer_config=dict(kv_transfer_config or {}),\n",
            "    )\n",
            "    if cfg.kv_transfer_config:\n",
            "        filled = fill_derived_kv_fields(cfg)\n",
            "        parsed_kv = MoRIIOConfig.parse(filled)\n",
            "        cfg = replace(cfg, kv_transfer_config=filled, kv_pool=bool(parsed_kv and parsed_kv.kv_pool_enabled))\n",
            "    return cfg\n",
        ]
    )
    return "".join(lines)


def _make_probe7_zero_copy_content() -> str:
    """Build a zero_copy.py matching verbatim Probe 7 lines 114-170, 200-260, 600-680."""
    lines: list[str] = [f"# pad line {i}\n" for i in range(1, 114)]
    # Lines 114-170
    lines.extend(
        [
            "class ZeroCopyController:\n",
            '    """本仓 APC 的**唯一实现**（引擎原生 adopt，零拷贝）。\n',
            "\n",
            "    ``engine_core`` 的调用形状：``admit`` / ``post_step(scheduled, finished)`` /\n",
            "    ``cached_tokens_of`` / ``finish`` / ``close`` / ``stats``。\n",
            "\n",
            "    Parameters\n",
            "    ----------\n",
            "    adapter:\n",
            "        ``EngineAdapter``（纯 CPU 单测可给自带 ``engine`` 的桩）。它提供\n",
            "        ``add_request(enqueue=False)`` / ``try_allocate_seq`` / ``add_sequence`` /\n",
            "        ``adopt_prefix_blocks`` / ``seq_block_table`` 这些引擎原生能力的透传。\n",
            "    config:\n",
            "        ``APCConfig``（容量与命中下限；开关不在这里）。\n",
            "    grain:\n",
            "        块大小（默认 ``KVSTORE_GRAIN`` = 128；1 个 hash 块 = 1 个物理块）。\n",
            "    states_provider:\n",
            "        取 ``gpu_states`` 张量的回调（``clone_state_slot(seq, states)`` 的第 2 参）。\n",
            "        默认按属性链探测（见 :meth:`_resolve_states`）。\n",
            '    """\n',
            "\n",
            "    def __init__(\n",
            "        self,\n",
            "        adapter: Any,\n",
            "        *,\n",
            "        config: APCConfig | None = None,\n",
            "        grain: int = KVSTORE_GRAIN,\n",
            "        model_fingerprint: str | None = None,\n",
            '        namespace: str = "di_v41",\n',
            "        states_provider: Any = None,\n",
            "    ) -> None:\n",
            "        self._adapter = adapter\n",
            "        self._config = config or APCConfig.from_env()\n",
            "        self._grain = int(grain) if grain > 0 else KVSTORE_GRAIN\n",
            "        self._states_provider = states_provider\n",
            "        #: 周期性 stats 快照的上次打印时刻（见 _log_periodic_stats）。\n",
            "        self._last_stats_log: float = 0.0\n",
            "        self._hasher = PrefixHasher(\n",
            "            model_fingerprint or _fingerprint_of(adapter),\n",
            "            block_size=self._grain,\n",
            "            namespace=namespace,\n",
            "        )\n",
            "        self._cache = APCCache(\n",
            "            block_size=self._grain,\n",
            "            min_hit_blocks=self._config.min_hit_blocks,\n",
            "            max_blocks=self._config.budget_blocks(_total_blocks_of(adapter)),\n",
            "        )\n",
            "        #: 登记候选：内部 rid → (该请求全部 128 块摘要, seq)。\n",
            "        self._pending: dict[str, tuple[tuple[bytes, ...], Any]] = {}\n",
            "        #: 已登记的片段（淘汰时按块反查，释放 state 槽）。\n",
            "        self._registered: list[APCRegistration] = []\n",
            "        #: 命中数（外部 rid → token 数）：done 帧 / usage 上报口径。\n",
            "        self._hit_tokens: dict[str, int] = {}\n",
            "        self._recent: OrderedDict[str, int] = OrderedDict()\n",
            "        self._stats = ZeroCopyStats()\n",
            '        self._disabled_reason = ""\n',
            "        self._diag_seen: set[str] = set()\n",
        ]
    )
    assert len(lines) == 170
    # Lines 171-199: helper stubs inside ZeroCopyController
    helper_lines = [
        "\n",
        "    def cached_tokens_of(self, rid: str) -> int:\n",
        "        return self._hit_tokens.get(str(rid), 0)\n",
        "\n",
        "    def _digests(self, ids: list[int]) -> tuple[bytes, ...]:\n",
        "        return tuple(compute_chained_digests(ids, grain=self._grain))\n",
        "\n",
        "    def _track_pending(self, internal: str, digests: tuple[bytes, ...], seq: Any) -> None:\n",
        "        self._pending[internal] = (digests, seq)\n",
        "\n",
        "    def _exempt(self, ids: list[int], sampling_params: Any, extra: Any) -> str | None:\n",
        "        return None\n",
        "\n",
        "    def _allocate_state_snapshot(self, engine: Any, seq: Any) -> int:\n",
        "        return engine.alloc_state_snapshot(seq)\n",
        "\n",
        "    def _release_state_slot(self, engine: Any, slot: int) -> None:\n",
        "        engine.release_state_slot(slot)\n",
        "\n",
        "    def _backfill_state(self, engine: Any, seq: Any, digests: Any, blocks: int) -> None:\n",
        "        pass\n",
        "\n",
        "    def _diag_skip(self, reason: str, seq: Any, **kw: Any) -> None:\n",
        "        pass\n",
        "\n",
        "    def _disable(self, reason: str) -> None:\n",
        "        self._disabled_reason = reason\n",
    ]
    lines.extend(helper_lines)
    while len(lines) < 199:
        lines.append("    # pad\n")
    assert len(lines) == 199

    # Lines 200-260
    lines.extend(
        [
            "\n",
            "    # ------------------------------------------------------------------ 准入\n",
            "    def admit(\n",
            "        self,\n",
            "        adapter: Any,\n",
            "        rid: str,\n",
            "        prompt_token_ids: list[int],\n",
            "        sampling_params: dict[str, Any],\n",
            "        extra: dict[str, Any],\n",
            "    ) -> Any:\n",
            '        """命中则按原生 adopt 挂上缓存块，否则走普通 add；返回引擎序列对象。"""\n',
            "        external_rid = str(rid)\n",
            "        ids = list(prompt_token_ids)\n",
            "        _t_admit = time.perf_counter()\n",
            "        if not self._disabled_reason:\n",
            "            try:\n",
            "                adopted = self._try_adopt(adapter, external_rid, ids, sampling_params, extra)\n",
            "                if adopted is not None:\n",
            "                    _admit_ms = (time.perf_counter() - _t_admit) * 1000\n",
            "                    if _admit_ms > 50:\n",
            '                        _logger.warning("apc-perf: adopt admit_ms=%.1f rid=%s ids=%d", _admit_ms, external_rid, len(ids))\n',
            "                    return adopted\n",
            "            except _AdoptAbort:\n",
            "                # 引擎调用已抛异常并 fail-stop（块锁可能未释放），本次及以后都走冷 prefill。\n",
            "                pass\n",
            "            except Exception:  # noqa: BLE001 - APC 是优化，任何异常都退回冷 prefill\n",
            '                self._stats.skip("adopt_error")\n',
            '                _logger.exception("apc adopt failed", extra={"rid": external_rid})\n',
            "        self._hit_tokens.pop(external_rid, None)\n",
            "        result = self._cold_add(adapter, external_rid, ids, sampling_params, extra)\n",
            "        _admit_ms = (time.perf_counter() - _t_admit) * 1000\n",
            "        if _admit_ms > 50:\n",
            '            _logger.warning("apc-perf: cold admit_ms=%.1f rid=%s ids=%d", _admit_ms, external_rid, len(ids))\n',
            "        return result\n",
            "\n",
            "    def _cold_add(\n",
            "        self,\n",
            "        adapter: Any,\n",
            "        rid: str,\n",
            "        ids: list[int],\n",
            "        sampling_params: dict[str, Any],\n",
            "        extra: dict[str, Any],\n",
            "    ) -> Any:\n",
            '        """普通 ``add_request``，并把它记进登记候选（prefill 跑完后进缓存）。"""\n',
            "        internal, seq = _unpack_add_result(adapter, rid, adapter.add_request(rid, ids, sampling_params, extra))\n",
            "        if seq is not None:\n",
            "            self._track_pending(internal, self._digests(ids), seq)\n",
            "        return seq\n",
            "\n",
            "    def _try_adopt(\n",
            "        self,\n",
            "        adapter: Any,\n",
            "        rid: str,\n",
            "        ids: list[int],\n",
            "        sampling_params: Mapping[str, Any],\n",
            "        extra: Mapping[str, Any],\n",
            "    ) -> Any | None:\n",
            '        """命中则 adopt；返回 ``None`` 表示要退回全量 prefill（原因已记进 skips）。"""\n',
            '        _perf = {"digest": 0.0, "match": 0.0}\n',
            "        reason = self._exempt(ids, sampling_params, extra)\n",
            "        if reason is not None:\n",
        ]
    )
    assert len(lines) == 260
    lines.append("            return None\n")
    lines.append("        return None\n")
    while len(lines) < 599:
        lines.append("    # pad\n")
    assert len(lines) == 599

    # Lines 600-680
    lines.extend(
        [
            "    def _register_segment(self, seq: Any, digests: tuple[bytes, ...], blocks: int) -> bool:\n",
            '        """登记 ``digests[:blocks]`` 里**新增**的那一段（已在索引里的只刷新 LRU）。"""\n',
            "        engine = _engine_of(self._adapter)\n",
            "        already = 0\n",
            "        for digest in digests[:blocks]:\n",
            "            if self._cache.lookup(digest) is None:\n",
            "                break\n",
            "            already += 1\n",
            "        if already >= blocks:\n",
            "            # 整段前缀都已在索引里：只刷新 LRU，不重复 pin。同一摘要重复登记会叠加引用，\n",
            "            # 而淘汰时每个摘要只解一次，多 pin 的块永远回不了 free list。\n",
            "            self._cache.touch(digests[:blocks])\n",
            "            if blocks > 0 and engine_has_per_seq_state(engine):\n",
            "                self._backfill_state(engine, seq, digests, blocks)\n",
            "            return False\n",
            "        state_slot = -1\n",
            "        if engine_has_per_seq_state(engine):\n",
            "            state_slot = self._allocate_state_snapshot(engine, seq)\n",
            "            if state_slot < 0:\n",
            "                # 拿不到边界快照 ⇒ 不登记（宁可少命中，不可错命中）。这条请求继续跑，\n",
            "                # 下一个对齐边界还会再试。每次失败都要计数（真机用它对照\n",
            "                # state_snapshot_unavailable 与丢命中的一一对应）。\n",
            '                self._stats.skip("state_snapshot_unavailable")\n',
            "                return False\n",
            "        block_ids = tuple(_block_table_of(seq)[:blocks])\n",
            "        if len(block_ids) < blocks or any(block_id <= 0 for block_id in block_ids):\n",
            "            self._release_state_slot(engine, state_slot)\n",
            '            self._diag_skip("register_blocks_unavailable", seq, want=blocks, got=len(block_ids))\n',
            "            return False\n",
            "        try:\n",
            "            _pin_blocks(engine, block_ids)\n",
            "        except Exception as exc:  # noqa: BLE001 - 上游裸 lock 可能被锁死：不再尝试\n",
            "            self._release_state_slot(engine, state_slot)\n",
            '            self._disable(f"pin_blocks_error: {type(exc).__name__}: {exc}")\n',
            "            return False\n",
            "        count = len(block_ids)\n",
            "        if already > 0:\n",
            "            # 已在索引里的前缀不重复持有：把这部分的 pin 对冲掉，只登记新增段。\n",
            "            _unpin_blocks(engine, block_ids[: min(already, count)])\n",
            "        if count <= already:\n",
            "            self._release_state_slot(engine, state_slot)\n",
            "            self._cache.touch(digests[:count])\n",
            "            return False\n",
            "        if count < blocks:\n",
            "            # 拿到的块比预期少：state 边界对不上，宁可不放这个快照。\n",
            "            self._release_state_slot(engine, state_slot)\n",
            "            state_slot = -1\n",
            "        new_digests = digests[already:count]\n",
            "        new_blocks = block_ids[already:count]\n",
            "        self._cache.register(new_digests, new_blocks, state_slot=state_slot)\n",
            "        self._registered.append(APCRegistration(new_digests, new_blocks, state_slot))\n",
            "        self._stats.registrations_total += 1\n",
            "        # WARNING 而不是 INFO：真机实测 kv_cache 组件的 INFO 被运行时级别过滤，而这条是\n",
            '        # "登记是否发生"的唯一直接证据（98k 场景每个前缀只出现一次，不吵）。\n',
            "        _logger.warning(\n",
            '            "apc template registered: blocks=%d tokens=%d state_id=%d cached=%d prompt_len=%d",\n',
            "            count - already,\n",
            "            (count - already) * self._grain,\n",
            "            state_slot,\n",
            '            int(getattr(seq, "num_cached_tokens", 0) or 0),\n',
            "            _prompt_len_of(seq),\n",
            "        )\n",
            "        return True\n",
            "\n",
            "    def _evict(self) -> None:\n",
            '        """超预算就按 LRU 淘汰：解 pin 归还块；片段整条被淘汰时归还 state 槽。"""\n',
            "        released = self._cache.evict_until()\n",
            "        if not released:\n",
            "            return\n",
            "        engine = _engine_of(self._adapter)\n",
            "        _unpin_blocks(engine, released)\n",
            "        released_set = set(released)\n",
            "        kept: list[APCRegistration] = []\n",
            "        for item in self._registered:\n",
            "            remaining = tuple(block_id for block_id in item.block_ids if block_id not in released_set)\n",
            "            if remaining:\n",
            "                kept.append(APCRegistration(item.digests[: len(remaining)], remaining, item.state_slot))\n",
            "            elif item.state_slot >= 0:\n",
            "                self._release_state_slot(engine, item.state_slot)\n",
            "        self._registered = kept\n",
            "        self._stats.evictions_total += len(released)\n",
        ]
    )
    assert len(lines) == 680
    return "".join(lines)


def _make_probe7_engine_core_content() -> str:
    """Build an engine_core.py matching verbatim Probe 7 lines 1478-1537."""
    lines: list[str] = ["class FakeEngineCore:\n"]
    while len(lines) < 1477:
        lines.append("    # pad\n")
    lines.extend(
        [
            "    def _build_prefix_cache(self) -> None:\n",
            '        """构造 APC 控制器，探测引擎能力，选定**登记时机**（两个官方虚函数优先）。\n',
            "\n",
            "        开关只有一个：``self.enable_prefix_cache``（来自 ``--enable-prefix-cache``）。\n",
            "        实现只有一个：``kv_cache.zero_copy.ZeroCopyController``（引擎原生 adopt）。\n",
            "\n",
            "        失败语义：能力不全 ⇒ **一行 ERROR 拒绝启动 APC**并把原因写进\n",
            '        ``apc_capability_report``（绝不静默降级成别的实现）；构造异常按"未开启"处理\n',
            "        （APC 是优化，绝不阻断启动）。\n",
            '        """\n',
            "        if not self.enable_prefix_cache:\n",
            '            self.apc_capability_report = "APC 未启用（未传 --enable-prefix-cache）"\n',
            "            return\n",
            "        adapter = self.adapter\n",
            "        if adapter is None:  # 防御：调用点都在 adapter 构造之后，正常不会发生\n",
            "            return\n",
            "        caps = probe_apc_capabilities(adapter)\n",
            "        blockers = apc_capability_blockers(caps)\n",
            "        if blockers:\n",
            "            self.apc_capability_report = describe_apc_capabilities(\n",
            '                caps, status=f"拒绝启动（缺 {\', \'.join(blockers)}）", timing="none"\n',
            "            )\n",
            "            # 一行 ERROR 说清缺什么：这是**唯一**的降级语义——拒绝 APC，而不是换实现。\n",
            "            logger.error(\n",
            '                "APC 拒绝启动：--enable-prefix-cache 已开启，但引擎缺少必需入口 %s。"\n',
            '                "本仓 APC 只有引擎原生 adopt_prefix_blocks 一条实现，不会退回到任何其它实现；"\n',
            '                "补齐后用 scripts/check_engine_bindings.sh 复核。详情：%s",\n',
            '                ", ".join(blockers),\n',
            "                self.apc_capability_report,\n",
            "            )\n",
            "            return\n",
            "        try:\n",
            "            from deepinfer_turbo.kv_cache.zero_copy import build_zero_copy_controller\n",
            "\n",
            "            controller: Any = build_zero_copy_controller(\n",
            "                adapter,\n",
            "                # 边界 state 快照的第 2 参走适配器的显式取法（探测顺序见 GPU_STATES_PATHS）；\n",
            "                # 取不到时控制器不登记、不命中（不是 fail-stop）。\n",
            "                states_provider=adapter.resolve_gpu_states,\n",
            "            )\n",
            "        except Exception:  # noqa: BLE001 - APC 初始化失败不阻断启动\n",
            '            logger.exception("prefix cache controller init failed; APC disabled")\n',
            "            return\n",
            "        if not apc_post_step_takes_lists(controller.post_step):\n",
            "            self.apc_capability_report = describe_apc_capabilities(\n",
            '                caps, status="拒绝启动（post_step 形状不符）", timing="none"\n',
            "            )\n",
            "            logger.error(\n",
            '                "APC 拒绝启动：控制器 post_step() 不接受 (scheduled, finished)——"\n',
            '                "kv_cache 侧被换成了别的实现，本仓只允许一个 APC 实现。详情：%s",\n',
            "                self.apc_capability_report,\n",
            "            )\n",
            "            return\n",
            "        self.prefix_cache = controller\n",
            "        # APC 命中数经 done 帧上报（cached_tokens / usage 口径）。\n",
            "        adapter.apc_hit_provider = controller.cached_tokens_of\n",
            "        self._apc_official_hook = self._install_official_save_hook(controller)\n",
            "        timing = self._apc_timing_label()\n",
            '        self.apc_capability_report = describe_apc_capabilities(caps, status="已启用", timing=timing)\n',
            '        logger.info("%s", self.apc_capability_report)\n',
        ]
    )
    assert len(lines) == 1537
    return "".join(lines)


def _seed_non_git_target(target: Path) -> dict[str, tuple[Path, str]]:
    files = {
        "env_check": (
            target / "deepinfer_turbo" / "entrypoints" / "cli" / "env_check.py",
            _make_probe4_env_check_content(),
        ),
        "serve": (
            target / "deepinfer_turbo" / "entrypoints" / "cli" / "serve.py",
            _make_probe45_serve_content(),
        ),
        "zero_copy": (
            target / "deepinfer_turbo" / "kv_cache" / "zero_copy.py",
            _make_probe7_zero_copy_content(),
        ),
        "engine_core": (
            target / "deepinfer_turbo" / "entrypoints" / "engine_core" / "engine_core.py",
            _make_probe7_engine_core_content(),
        ),
    }
    for path, content in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return files


def test_installer_check_apply_idempotent_drift_and_revert(tmp_path: Path) -> None:
    target = tmp_path / "DeepInfer-turbo"
    target.mkdir()
    assert not (target / ".git").exists()
    patches_dir = tmp_path / "empty_patches"

    existing_init = (
        target
        / "deepinfer_turbo"
        / "kv_cache"
        / "transfer"
        / "backends"
        / "__init__.py"
    )
    existing_init.parent.mkdir(parents=True)
    existing_init.write_text("# original placeholder\n", encoding="utf-8")

    rc_before = installer.main(
        ["--target", str(target), "--overlay", str(_OVERLAY_DIR), "--patches", str(patches_dir), "--check"]
    )
    assert rc_before == 1

    res1 = installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert len(res1["copied"]) == 4
    assert res1["unchanged"] == []

    report = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert report.all_ok is True
    assert installer.main(
        ["--target", str(target), "--overlay", str(_OVERLAY_DIR), "--patches", str(patches_dir), "--check", "--json"]
    ) == 0

    res2 = installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert res2["copied"] == []
    assert len(res2["unchanged"]) == 4

    worker_file = target / "deepinfer_turbo" / "kv_cache" / "worker_agent.py"
    worker_file.write_text("# drifted\n", encoding="utf-8")
    drifted_report = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert not drifted_report.all_ok
    assert any(e.status == "drifted" for e in drifted_report.overlay_files)
    installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert installer.check_installation(target, _OVERLAY_DIR, patches_dir).all_ok is True

    rev = installer.revert_installation(target, patches_dir)
    assert len(rev["restored"]) == 1
    assert len(rev["removed"]) == 3
    assert existing_init.read_text(encoding="utf-8") == "# original placeholder\n"
    assert not worker_file.exists()
    assert not (target / installer.BACKUP_DIR_NAME).exists()


@pytest.mark.parametrize("prefer_patch_bin", [True, False])
def test_non_git_all_four_patches_apply_idempotent_revert_and_e2e_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefer_patch_bin: bool,
) -> None:
    target = tmp_path / "DeepInfer-turbo-nongit"
    seeded = _seed_non_git_target(target)
    assert not (target / ".git").exists()

    expected_patches = [
        "0001-serve-role-n-kv-pool.patch",
        "0002-env-check-mooncake-store.patch",
        "0003-zero-copy-l2-cascade.patch",
        "0004-engine-core-l2-hook.patch",
    ]

    # 1. Check reports all 4 patches applicable before apply.
    rep_before = installer.check_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert not rep_before.all_ok
    status_by_name = {p.patch_name: p.status for p in rep_before.patches}
    for pname in expected_patches:
        assert status_by_name[pname] == "applicable"

    # 2. Apply overlay + all 4 patches cleanly on non-git target.
    res1 = installer.apply_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert res1["patches_applied"] == expected_patches

    # Verify backup manifest recorded all 4 patched originals.
    manifest = json.loads(
        (target / installer.BACKUP_DIR_NAME / installer.MANIFEST_NAME).read_text(encoding="utf-8")
    )
    assert len(manifest["patched_files"]) == 4

    # 3. Idempotent check & second apply.
    rep_after = installer.check_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert rep_after.all_ok is True
    assert all(p.status == "applied" for p in rep_after.patches)
    res2 = installer.apply_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert res2["copied"] == []
    assert res2["patches_applied"] == []

    # ------------------------------------------------------------------
    # Runtime check 1: patched env_check.py (0002)
    # ------------------------------------------------------------------
    env_path, orig_env = seeded["env_check"]
    patched_env = env_path.read_text(encoding="utf-8")

    class EnvCheckError(RuntimeError):
        pass

    env_ns: dict[str, Any] = {"ServeConfig": object, "EnvCheckError": EnvCheckError}
    exec(compile(patched_env, str(env_path), "exec"), env_ns)
    check_fn = env_ns["check_transfer_engine"]

    fake_mc = types.ModuleType("mooncake")
    fake_engine = types.ModuleType("mooncake.engine")
    fake_store = types.ModuleType("mooncake.store")
    monkeypatch.setitem(sys.modules, "mooncake", fake_mc)
    monkeypatch.setitem(sys.modules, "mooncake.engine", fake_engine)
    monkeypatch.delitem(sys.modules, "mooncake.store", raising=False)

    # Verify RTLD_GLOBAL OpenSSL 3 preload runs strictly BEFORE importing mooncake.engine/store.
    import ctypes
    import importlib

    events: list[str] = []
    real_import = importlib.import_module

    def _spy_cdll(name: str, mode: int = 0) -> object:
        if mode == ctypes.RTLD_GLOBAL and name in (
            "/usr/lib64/libcrypto.so.3",
            "/usr/lib64/libssl.so.3",
        ):
            events.append(f"preload:{name}")
        raise OSError("not present in unit test")

    def _spy_import(name: str, package: str | None = None) -> Any:
        if name.startswith("mooncake."):
            events.append(f"import:{name}")
        return real_import(name, package)

    monkeypatch.setattr(ctypes, "CDLL", _spy_cdll)
    monkeypatch.setattr(importlib, "import_module", _spy_import)

    assert check_fn(types.SimpleNamespace(is_pd=False, kv_pool=False, role="N")) is None
    assert events == []

    assert check_fn(types.SimpleNamespace(is_pd=True, kv_pool=False, role="P")) == "mooncake.engine"
    assert events == [
        "preload:/usr/lib64/libcrypto.so.3",
        "preload:/usr/lib64/libssl.so.3",
        "import:mooncake.engine",
    ]

    events.clear()
    with pytest.raises(EnvCheckError, match="mooncake.store"):
        check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N"))
    monkeypatch.setitem(sys.modules, "mooncake.store", fake_store)
    events.clear()
    assert check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N")) == "mooncake.engine+store"
    assert events == [
        "preload:/usr/lib64/libcrypto.so.3",
        "preload:/usr/lib64/libssl.so.3",
        "import:mooncake.engine",
        "import:mooncake.store",
    ]
    monkeypatch.undo()

    # ------------------------------------------------------------------
    # Runtime check 2: patched serve.py (0001)
    # ------------------------------------------------------------------
    serve_path, orig_serve = seeded["serve"]
    patched_serve = serve_path.read_text(encoding="utf-8")

    class ConfigError(ValueError):
        pass

    @dataclass
    class FakeServeConfig:
        model: str
        role: str
        data_parallel_size: int
        context_parallel_size: int
        port: int
        router_ip: str
        router_ping_port: int
        handshake_port: int
        notify_port: int
        pd_layout: dict[str, dict[str, int]] | None
        kv_transfer_config: dict[str, Any]
        kv_pool: bool = False

    class FakeMoRIIOConfig:
        REQUIRED_EXTRA = (
            "http_port",
            "handshake_port",
            "notify_port",
            "use_ascend_direct",
            "prefill",
            "decode",
        )
        POOLING = {"MooncakeConnector": False, "MooncakeStoreConnector": True}

        def __init__(self, kv_pool_enabled: bool) -> None:
            self.kv_pool_enabled = kv_pool_enabled

        @classmethod
        def parse(cls, raw: dict[str, Any]) -> FakeMoRIIOConfig:
            if "kv_role" not in raw:
                raise KeyError("kv_role")
            connector = raw["kv_connector"]
            if connector not in cls.POOLING:
                raise KeyError(connector)
            extra = raw["kv_connector_extra_config"]
            for req in cls.REQUIRED_EXTRA:
                if req not in extra:
                    raise KeyError(req)
            for side in ("prefill", "decode"):
                layout = extra[side]
                if layout["dp_size"] < 1 or layout["tp_size"] < 1:
                    raise ValueError(f"invalid {side} layout")
            return cls(kv_pool_enabled=cls.POOLING[connector])

    serve_ns: dict[str, Any] = {
        "Any": Any,
        "ROLE_TO_KV_ROLE": {"P": "kv_producer", "D": "kv_consumer", "N": None},
        "ConfigError": ConfigError,
        "ServeConfig": FakeServeConfig,
        "MoRIIOConfig": FakeMoRIIOConfig,
        "replace": replace,
        "parse_kv_transfer_config": lambda raw: dict(raw) if raw is not None else None,
    }
    exec(compile(patched_serve, str(serve_path), "exec"), serve_ns)
    parse_fn = serve_ns["parse_serve_snippet"]
    resolve_fn = serve_ns["resolve_kv_role"]

    def _make_args(role: str, kv_cfg: dict[str, Any] | None) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            model="DeepSeek-V4.1-Flash",
            role=role,
            data_parallel_size=8,
            context_parallel_size=1,
            port=8000,
            router_ip="127.0.0.1",
            router_ping_port=9000,
            handshake_port=0,
            notify_port=0,
            kv_transfer_config=kv_cfg,
        )

    cfg_n = parse_fn(_make_args("N", {"kv_connector": "MooncakeStoreConnector"}))
    assert cfg_n.kv_pool is True
    assert cfg_n.pd_layout is None
    assert cfg_n.kv_transfer_config["kv_role"] == "kv_both"
    extra_n = cfg_n.kv_transfer_config["kv_connector_extra_config"]
    assert extra_n["prefill"] == {"dp_size": 8, "tp_size": 1}
    assert extra_n["decode"] == {"dp_size": 8, "tp_size": 1}
    assert extra_n["store"] == {"tenant": ["block", "swa"], "ttl": 3600}

    with pytest.raises(ConfigError, match="expected kv_both"):
        resolve_fn({"kv_connector": "MooncakeStoreConnector", "kv_role": "kv_producer"}, "N")
    with pytest.raises(ConfigError, match="MooncakeStoreConnector"):
        parse_fn(_make_args("N", {"kv_connector": "MooncakeConnector"}))

    # ------------------------------------------------------------------
    # Runtime check 3: patched zero_copy.py (0003) + engine_core.py (0004) E2E
    # ------------------------------------------------------------------
    zc_path, orig_zc = seeded["zero_copy"]
    ec_path, orig_ec = seeded["engine_core"]
    patched_zc = zc_path.read_text(encoding="utf-8")
    patched_ec = ec_path.read_text(encoding="utf-8")

    @dataclass
    class FakePrefixHasher:
        fingerprint: str
        block_size: int = KVSTORE_GRAIN
        namespace: str = "di_v41"

    @dataclass
    class FakeAPCRegistration:
        digests: tuple[bytes, ...]
        block_ids: tuple[int, ...]
        state_slot: int

    class FakeAPCConfig:
        min_hit_blocks = 1

        @classmethod
        def from_env(cls) -> FakeAPCConfig:
            return cls()

        def budget_blocks(self, total: int) -> int:
            return max(1, total // 5)

    class FakeAPCCache:
        def __init__(self, **kw: Any) -> None:
            self.entries: dict[bytes, int] = {}
            self.to_evict: list[int] = []

        def lookup(self, digest: bytes) -> int | None:
            return self.entries.get(digest)

        def touch(self, digests: Any) -> None:
            pass

        def register(self, digests: tuple[bytes, ...], blocks: tuple[int, ...], *, state_slot: int) -> None:
            for d, b in zip(digests, blocks):
                self.entries[d] = b

        def evict_until(self) -> list[int]:
            out = list(self.to_evict)
            self.to_evict.clear()
            return out

    class FakeStats:
        registrations_total = 0
        evictions_total = 0

        def skip(self, reason: str) -> None:
            pass

    class _AdoptAbort(Exception):
        pass

    class FakeSeq:
        def __init__(self, rid: str, blocks: list[int], prompt_len: int, state_id: int = 3) -> None:
            self.rid = rid
            self.block_table = list(blocks)
            self.prompt_len = prompt_len
            self.state_id = state_id
            self.num_cached_tokens = 0
            self.cached_hit_tokens = 0

    class FakeEngine:
        def __init__(self) -> None:
            self.state_manager = object()
            self.pinned: list[tuple[int, ...]] = []
            self.unpinned: list[list[int]] = []
            self.released_states: list[int] = []

        def alloc_state_snapshot(self, seq: Any) -> int:
            return 5

        def release_state_slot(self, slot: int) -> None:
            self.released_states.append(slot)

    class FakeAdapter:
        def __init__(self, engine: FakeEngine, kv_ext_call: Any) -> None:
            self.engine = engine
            self.kv_ext_call = kv_ext_call
            self.apc_hit_provider: Any = None
            self.enqueued: list[FakeSeq] = []
            self.freed: list[FakeSeq] = []

        def tokenizer_hash(self) -> str:
            return "tok-v41"

        def resolve_gpu_states(self) -> Any:
            return None

        def add_request(self, rid: str, ids: list[int], sp: Any, ex: Any, enqueue: bool = True) -> tuple[str, FakeSeq]:
            n_blks = max(2, (len(ids) + KVSTORE_GRAIN - 1) // KVSTORE_GRAIN)
            return f"int-{rid}", FakeSeq(rid, list(range(10, 10 + n_blks)), prompt_len=len(ids))

        def try_allocate_seq(self, seq: FakeSeq) -> bool:
            return True

        def add_sequence(self, seq: FakeSeq) -> None:
            self.enqueued.append(seq)

        def free_seq(self, seq: FakeSeq) -> None:
            self.freed.append(seq)

    zc_ns: dict[str, Any] = {
        "Any": Any,
        "Mapping": Mapping,
        "OrderedDict": OrderedDict,
        "time": time,
        "_logger": logging.getLogger("test.zero_copy"),
        "KVSTORE_GRAIN": KVSTORE_GRAIN,
        "compute_chained_digests": compute_chained_digests,
        "PrefixHasher": FakePrefixHasher,
        "APCConfig": FakeAPCConfig,
        "APCCache": FakeAPCCache,
        "APCRegistration": FakeAPCRegistration,
        "ZeroCopyStats": FakeStats,
        "_AdoptAbort": _AdoptAbort,
        "_fingerprint_of": lambda adapter: "legacy-unknown",
        "_total_blocks_of": lambda adapter: 100,
        "_engine_of": lambda adapter: adapter.engine,
        "_unpack_add_result": lambda adapter, rid, res: res,
        "engine_has_per_seq_state": lambda engine: engine.state_manager is not None,
        "_block_table_of": lambda seq: seq.block_table,
        "_pin_blocks": lambda engine, blks: engine.pinned.append(tuple(blks)),
        "_unpin_blocks": lambda engine, blks: engine.unpinned.append(list(blks)),
        "_prompt_len_of": lambda seq: seq.prompt_len,
    }
    exec(compile(patched_zc, str(zc_path), "exec"), zc_ns)
    ZeroCopyControllerCls = zc_ns["ZeroCopyController"]

    # Provide synthetic deepinfer_turbo.kv_cache.{zero_copy,transfer.config} modules for 0004's lazy imports.
    fake_zc_mod = types.ModuleType("deepinfer_turbo.kv_cache.zero_copy")
    fake_zc_mod.build_zero_copy_controller = lambda adapter, states_provider=None: ZeroCopyControllerCls(  # type: ignore[attr-defined]
        adapter, states_provider=states_provider
    )
    fake_cfg_mod = types.ModuleType("deepinfer_turbo.kv_cache.transfer.config")
    fake_cfg_mod.MoRIIOConfig = FakeMoRIIOConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "deepinfer_turbo.kv_cache.zero_copy", fake_zc_mod)
    monkeypatch.setitem(sys.modules, "deepinfer_turbo.kv_cache.transfer.config", fake_cfg_mod)

    # Wire patched engine_core._build_prefix_cache (0004) with real L2CascadeHook!
    ec_ns: dict[str, Any] = {
        "Any": Any,
        "logger": logging.getLogger("test.engine_core"),
        "probe_apc_capabilities": lambda adapter: {},
        "apc_capability_blockers": lambda caps: [],
        "describe_apc_capabilities": lambda caps, status, timing: f"APC {status} ({timing})",
        "apc_post_step_takes_lists": lambda fn: True,
    }
    exec(compile(patched_ec, str(ec_path), "exec"), ec_ns)
    FakeEngineCoreCls = ec_ns["FakeEngineCore"]

    stored_kv: set[str] = set()
    stored_st: set[str] = set()
    store_started = threading.Event()
    allow_store_finish = threading.Event()
    block_next_store = False

    def kv_ext_call(action: str, **kwargs: Any) -> dict[str, Any]:
        if action == "init":
            return {"ok": True}
        if action == "info":
            return {
                "ok": True,
                "block_nbytes": 114048,
                "state_nbytes": 3059232,
                "dtype": "uint8",
                "tp_size": 1,
                "cp_size": 1,
                "has_state": True,
            }
        if action == "exists":
            return {
                "ok": True,
                "kv_exists": [1 if k in stored_kv else 0 for k in kwargs["kv_keys"]],
                "state_exists": [1 if k in stored_st else 0 for k in kwargs["state_keys"]],
            }
        if action == "load":
            return {"ok": True, "loaded_blocks": len(kwargs["block_ids"]), "loaded_state": True}
        if action == "store":
            if block_next_store:
                store_started.set()
                assert allow_store_finish.wait(timeout=5.0)
            stored_kv.update(kwargs["kv_keys"])
            if kwargs.get("state_key"):
                stored_st.add(kwargs["state_key"])
            if kwargs.get("on_hbm_copied"):
                kwargs["on_hbm_copied"]()
            return {"ok": True, "stored_blocks": len(kwargs["block_ids"]), "stored_state": True}
        if action == "close":
            return {"ok": True}
        raise AssertionError(f"unexpected action: {action}")

    engine = FakeEngine()
    adapter = FakeAdapter(engine, kv_ext_call)
    ec = FakeEngineCoreCls()
    ec.enable_prefix_cache = True
    ec.adapter = adapter
    ec.model = "DeepSeek-V4.1-Flash"
    ec.kv_transfer_config = dict(cfg_n.kv_transfer_config)
    ec._install_official_save_hook = lambda ctrl: None
    ec._apc_timing_label = lambda: "post_schedule"

    # Provide post_step attribute expected by apc_post_step_takes_lists.
    ZeroCopyControllerCls.post_step = lambda self, scheduled, finished: None

    ec._build_prefix_cache()
    ctrl = ec.prefix_cache
    assert ctrl._l2_hook is not None
    assert ctrl._hasher.fingerprint == ctrl._l2_hook.fingerprint
    assert ctrl._hasher.fingerprint != "legacy-unknown"

    # Exercise patched _register_segment -> async L2 store -> _evict deferral!
    tokens = list(range(KVSTORE_GRAIN * 2 + 5))
    digests = ctrl._digests(tokens)
    seq_reg = FakeSeq("r-reg", blocks=[21, 22, 23], prompt_len=len(tokens))

    block_next_store = True
    assert ctrl._register_segment(seq_reg, digests, 2) is True
    assert store_started.wait(timeout=5.0)

    # Trigger _evict while async L2 store is still in flight -> must DEFER unpin and state release!
    ctrl._cache.to_evict = [21, 22]
    ctrl._evict()
    assert engine.unpinned == []
    assert engine.released_states == []

    # Release async store -> deferred unpin [21, 22] and state slot 5 fire cleanly!
    allow_store_finish.set()
    ctrl._l2_hook.drain_and_close()
    assert sorted(b for batch in engine.unpinned for b in batch) == [21, 22]
    assert engine.released_states == [5]

    # Exercise patched admit() L1 miss -> L2 cascade hit on a fresh controller!
    ec2 = FakeEngineCoreCls()
    ec2.enable_prefix_cache = True
    adapter2 = FakeAdapter(FakeEngine(), kv_ext_call)
    ec2.adapter = adapter2
    ec2.model = "DeepSeek-V4.1-Flash"
    ec2.kv_transfer_config = dict(cfg_n.kv_transfer_config)
    ec2._install_official_save_hook = lambda ctrl: None
    ec2._apc_timing_label = lambda: "post_schedule"
    ec2._build_prefix_cache()
    ctrl2 = ec2.prefix_cache
    assert ctrl2._hasher.fingerprint == ctrl._hasher.fingerprint

    admitted_seq = ctrl2.admit(adapter2, "req-l2-hit", tokens, {}, {})
    assert admitted_seq is not None
    assert admitted_seq.num_cached_tokens == KVSTORE_GRAIN * 2
    assert ctrl2.cached_tokens_of("req-l2-hit") == KVSTORE_GRAIN * 2
    ctrl2._l2_hook.drain_and_close()

    # 4. Full revert restores ALL 4 files byte-for-byte and removes backup dir.
    rev = installer.revert_installation(
        target, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    for pname in expected_patches:
        assert pname in rev["patches_reverted"]
    assert env_path.read_text(encoding="utf-8") == orig_env
    assert serve_path.read_text(encoding="utf-8") == orig_serve
    assert zc_path.read_text(encoding="utf-8") == orig_zc
    assert ec_path.read_text(encoding="utf-8") == orig_ec
    assert not (target / installer.BACKUP_DIR_NAME).exists()


def test_dual_master_scripts_syntax_and_dry_run() -> None:
    start_sh = _SCRIPTS_DIR / "start_dual_mooncake_masters.sh"
    stop_sh = _SCRIPTS_DIR / "stop_dual_mooncake_masters.sh"

    for script in (start_sh, stop_sh):
        syn = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert syn.returncode == 0, syn.stderr

    dry = subprocess.run(
        ["bash", str(start_sh), "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert dry.returncode == 0, dry.stderr
    assert "block_master" in dry.stdout
    assert "swa_master" in dry.stdout
    assert "--rpc_port=50151" in dry.stdout
    assert "--rpc_port=50251" in dry.stdout
    assert "--metrics_port=9103" in dry.stdout
    assert "--metrics_port=9203" in dry.stdout
    assert "--client_active_ttl_sec=60" in dry.stdout
    assert "--client_live_ttl_sec" not in dry.stdout
    assert dry.stdout.count("--enable_http_metadata_server=false") == 2

    dry_http = subprocess.run(
        ["bash", str(start_sh), "--dry-run", "--metadata-server", "http://127.0.0.1:8080/metadata"],
        capture_output=True,
        text=True,
    )
    assert dry_http.returncode == 0, dry_http.stderr
    assert "--enable_http_metadata_server=false" not in dry_http.stdout

    bad = subprocess.run(
        ["bash", str(start_sh), "--dry-run"],
        env={"PATH": "/usr/bin:/bin", "BLOCK_MASTER_PORT": "50151", "SWA_MASTER_PORT": "50151"},
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2

    # Single-host protocol=ascend defaults ASCEND_USE_SHMEM=1 & MC_ASCEND_USE_SHMEM=1,
    # rejects loopback, and honors optional MOONCAKE_MASTER_LD_PRELOAD.
    bad_ascend_loopback = subprocess.run(
        ["bash", str(start_sh), "--dry-run", "--protocol", "ascend", "--host-ip", "127.0.0.1"],
        capture_output=True,
        text=True,
    )
    assert bad_ascend_loopback.returncode == 2

    dry_ascend = subprocess.run(
        ["bash", str(start_sh), "--dry-run", "--protocol", "ascend", "--host-ip", "198.51.100.10"],
        env={
            "PATH": "/usr/bin:/bin",
            "MOONCAKE_MASTER_LD_PRELOAD": "/usr/lib64/libcrypto.so.3:/usr/lib64/libssl.so.3",
        },
        capture_output=True,
        text=True,
    )
    assert dry_ascend.returncode == 0, dry_ascend.stderr
    assert "ASCEND_USE_SHMEM=1 MC_ASCEND_USE_SHMEM=1" in dry_ascend.stdout
    assert "LD_PRELOAD=/usr/lib64/libcrypto.so.3:/usr/lib64/libssl.so.3" in dry_ascend.stdout
    assert "--protocol ascend" in dry_ascend.stdout

    # Explicit opt-out (e.g. multi-host) is preserved.
    dry_ascend_optout = subprocess.run(
        ["bash", str(start_sh), "--dry-run", "--protocol", "ascend", "--host-ip", "198.51.100.10"],
        env={"PATH": "/usr/bin:/bin", "ASCEND_USE_SHMEM": "0", "MC_ASCEND_USE_SHMEM": "0"},
        capture_output=True,
        text=True,
    )
    assert dry_ascend_optout.returncode == 0, dry_ascend_optout.stderr
    assert "ASCEND_USE_SHMEM=0 MC_ASCEND_USE_SHMEM=0" in dry_ascend_optout.stdout


@pytest.mark.parametrize("hang_close", [False, True])
def test_store_segment_holder_sigterm_exits_cleanly_under_1s(
    tmp_path: Path,
    hang_close: bool,
) -> None:
    """Verify store_segment_holder.py exits with code 0 within <1s on SIGTERM even if close() hangs."""
    import os
    import signal

    fake_pkg = tmp_path / "fake_site" / "mooncake"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    close_body = "import time; time.sleep(30)" if hang_close else "return 0"
    (fake_pkg / "store.py").write_text(
        "import signal\n"
        "class MooncakeDistributedStore:\n"
        "    def setup(self, *args, **kwargs):\n"
        "        # Simulate a C++ extension clobbering SIGTERM during setup().\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "        return 0\n"
        "    def close(self):\n"
        f"        {close_body}\n",
        encoding="utf-8",
    )

    ready_file = tmp_path / "block_store.ready"
    holder_py = _SCRIPTS_DIR / "store_segment_holder.py"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path / "fake_site") + os.pathsep + env.get("PYTHONPATH", "")
    env["ASCEND_RT_VISIBLE_DEVICES"] = ""

    with subprocess.Popen(
        [
            sys.executable,
            str(holder_py),
            "--pool",
            "block",
            "--master",
            "127.0.0.1:50151",
            "--local-hostname",
            "127.0.0.1:18101",
            "--segment-bytes",
            "4096",
            "--local-buffer-bytes",
            "1024",
            "--close-timeout",
            "0.2",
            "--ready-file",
            str(ready_file),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                assert proc.poll() is None, f"holder exited early: {proc.communicate()}"
                time.sleep(0.02)
            if not ready_file.exists():
                proc.kill()
                out, err = proc.communicate(timeout=2.0)
                pytest.fail(
                    f"ready_file not created within 5.0s; stdout={out!r} stderr={err!r}"
                )

            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=2.0)
            elapsed = time.monotonic() - t0
            assert rc == 0
            assert elapsed < 1.0
            assert not ready_file.exists()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

