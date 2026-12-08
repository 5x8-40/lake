# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for apply_to_deepinfer_turbo.py, patches, and scripts."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

import apply_to_deepinfer_turbo as installer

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

    # Minimal wrapper around exact lines 499-558 from Probe 4
    lines.extend(
        [
            "def parse_serve_snippet(args: Any) -> ServeConfig:\n",
            '    model = args.model\n',
            "    # --kv-transfer-config：池化开关写在 kv_connector 里；kv_role 由 --role 推导\n",
            "    kv_transfer_config = parse_kv_transfer_config(args.kv_transfer_config)\n",
            "    if kv_transfer_config is not None and not kv_transfer_config:\n",
            "        kv_transfer_config = None  # 空对象等价于没给（P/D 由校验层报\"必须提供\"）\n",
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


def _seed_non_git_target(target: Path) -> tuple[Path, Path, str, str]:
    env_check_path = target / "deepinfer_turbo" / "entrypoints" / "cli" / "env_check.py"
    serve_path = target / "deepinfer_turbo" / "entrypoints" / "cli" / "serve.py"
    env_check_path.parent.mkdir(parents=True, exist_ok=True)
    orig_env = _make_probe4_env_check_content()
    orig_serve = _make_probe45_serve_content()
    env_check_path.write_text(orig_env, encoding="utf-8")
    serve_path.write_text(orig_serve, encoding="utf-8")
    return env_check_path, serve_path, orig_env, orig_serve


def test_installer_check_apply_idempotent_drift_and_revert(tmp_path: Path) -> None:
    target = tmp_path / "DeepInfer-turbo"
    target.mkdir()
    assert not (target / ".git").exists()
    patches_dir = tmp_path / "empty_patches"

    # Seed a pre-existing file that will be overwritten by overlay to verify backup/restore.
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
def test_non_git_all_patches_apply_idempotent_revert_and_runtime_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefer_patch_bin: bool,
) -> None:
    target = tmp_path / "DeepInfer-turbo-nongit"
    env_check_path, serve_path, orig_env, orig_serve = _seed_non_git_target(target)
    assert not (target / ".git").exists()

    # Check reports both patches applicable before apply.
    rep_before = installer.check_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert not rep_before.all_ok
    status_by_name = {p.patch_name: p.status for p in rep_before.patches}
    assert status_by_name["0001-serve-role-n-kv-pool.patch"] == "applicable"
    assert status_by_name["0002-env-check-mooncake-store.patch"] == "applicable"

    # Apply overlay + all patches cleanly on non-git target.
    res1 = installer.apply_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert "0001-serve-role-n-kv-pool.patch" in res1["patches_applied"]
    assert "0002-env-check-mooncake-store.patch" in res1["patches_applied"]

    patched_env = env_check_path.read_text(encoding="utf-8")
    patched_serve = serve_path.read_text(encoding="utf-8")
    assert 'importlib.import_module("mooncake.store")' in patched_env
    assert 'return "mooncake.engine+store"' in patched_env

    # Verify manifest recorded both pre-patch originals.
    manifest = json.loads(
        (target / installer.BACKUP_DIR_NAME / installer.MANIFEST_NAME).read_text(encoding="utf-8")
    )
    assert "deepinfer_turbo/entrypoints/cli/env_check.py" in manifest["patched_files"]
    assert "deepinfer_turbo/entrypoints/cli/serve.py" in manifest["patched_files"]

    # Idempotent check & second apply.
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

    # --- Runtime verification 1: patched env_check.py ---
    class EnvCheckError(RuntimeError):
        pass

    env_ns: dict[str, Any] = {"ServeConfig": object, "EnvCheckError": EnvCheckError}
    exec(compile(patched_env, str(env_check_path), "exec"), env_ns)
    check_fn = env_ns["check_transfer_engine"]

    fake_mc = types.ModuleType("mooncake")
    fake_engine = types.ModuleType("mooncake.engine")
    fake_store = types.ModuleType("mooncake.store")
    monkeypatch.setitem(sys.modules, "mooncake", fake_mc)
    monkeypatch.setitem(sys.modules, "mooncake.engine", fake_engine)
    monkeypatch.delitem(sys.modules, "mooncake.store", raising=False)

    assert check_fn(types.SimpleNamespace(is_pd=False, kv_pool=False, role="N")) is None
    assert check_fn(types.SimpleNamespace(is_pd=True, kv_pool=False, role="P")) == "mooncake.engine"
    with pytest.raises(EnvCheckError, match="mooncake.store"):
        check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N"))
    monkeypatch.setitem(sys.modules, "mooncake.store", fake_store)
    assert check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N")) == "mooncake.engine+store"

    # --- Runtime verification 2: patched serve.py + MoRIIOConfig.parse ---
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
        """Mirrors transfer/config.py MoRIIOConfig.from_dict + _normalize_extra checks."""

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

    # 1) role=N + MooncakeStoreConnector (minimal config, no kv_role / no prefill/decode / no store)
    cfg_n = parse_fn(_make_args("N", {"kv_connector": "MooncakeStoreConnector"}))
    assert cfg_n.kv_pool is True
    assert cfg_n.pd_layout is None
    assert cfg_n.kv_transfer_config["kv_role"] == "kv_both"
    extra_n = cfg_n.kv_transfer_config["kv_connector_extra_config"]
    assert extra_n["prefill"] == {"dp_size": 8, "tp_size": 1}
    assert extra_n["decode"] == {"dp_size": 8, "tp_size": 1}
    assert extra_n["store"] == {"tenant": ["block", "swa"], "ttl": 3600}

    # 2) role=N + MooncakeStoreConnector + explicit kv_role="kv_both" -> accepted
    cfg_n_both = parse_fn(
        _make_args("N", {"kv_connector": "MooncakeStoreConnector", "kv_role": "kv_both"})
    )
    assert cfg_n_both.kv_pool is True
    assert cfg_n_both.kv_transfer_config["kv_role"] == "kv_both"

    # 3) role=N + MooncakeStoreConnector + wrong kv_role -> rejected
    with pytest.raises(ConfigError, match="expected kv_both"):
        resolve_fn({"kv_connector": "MooncakeStoreConnector", "kv_role": "kv_producer"}, "N")

    # 4) role=N + MooncakeConnector (pure PD connector) -> still rejected!
    with pytest.raises(ConfigError, match="MooncakeStoreConnector"):
        parse_fn(_make_args("N", {"kv_connector": "MooncakeConnector"}))

    # 5) role=P + MooncakeConnector -> unchanged P/D behavior
    cfg_p = parse_fn(
        _make_args(
            "P",
            {
                "kv_connector": "MooncakeConnector",
                "kv_connector_extra_config": {
                    "prefill": {"dp_size": 4, "tp_size": 1},
                    "decode": {"dp_size": 4, "tp_size": 1},
                },
            },
        )
    )
    assert cfg_p.kv_pool is False
    assert cfg_p.kv_transfer_config["kv_role"] == "kv_producer"
    assert cfg_p.pd_layout == {
        "prefill": {"dp_size": 4, "tp_size": 1},
        "decode": {"dp_size": 4, "tp_size": 1},
    }

    # Full revert restores both env_check.py and serve.py byte-for-byte and removes backup dir.
    rev = installer.revert_installation(
        target, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert "0001-serve-role-n-kv-pool.patch" in rev["patches_reverted"]
    assert "0002-env-check-mooncake-store.patch" in rev["patches_reverted"]
    assert env_check_path.read_text(encoding="utf-8") == orig_env
    assert serve_path.read_text(encoding="utf-8") == orig_serve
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

    # Port collision must be rejected.
    bad = subprocess.run(
        ["bash", str(start_sh), "--dry-run"],
        env={"PATH": "/usr/bin:/bin", "BLOCK_MASTER_PORT": "50151", "SWA_MASTER_PORT": "50151"},
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2
