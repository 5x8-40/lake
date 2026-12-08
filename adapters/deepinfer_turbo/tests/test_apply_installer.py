# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for apply_to_deepinfer_turbo.py, patches, and scripts."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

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

    # 1. Before apply: --check exits 1 and flags missing/drifted.
    rc_before = installer.main(
        ["--target", str(target), "--overlay", str(_OVERLAY_DIR), "--patches", str(patches_dir), "--check"]
    )
    assert rc_before == 1

    # 2. First --apply installs everything and backs up pre-existing __init__.py.
    res1 = installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert len(res1["copied"]) == 4
    assert res1["unchanged"] == []

    # 3. --check now passes with exit code 0.
    report = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert report.all_ok is True
    assert installer.main(
        ["--target", str(target), "--overlay", str(_OVERLAY_DIR), "--patches", str(patches_dir), "--check", "--json"]
    ) == 0

    # 4. Second --apply is completely idempotent.
    res2 = installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert res2["copied"] == []
    assert len(res2["unchanged"]) == 4

    # 5. Manual drift is detected by --check and repaired by --apply.
    worker_file = target / "deepinfer_turbo" / "kv_cache" / "worker_agent.py"
    worker_file.write_text("# drifted\n", encoding="utf-8")
    drifted_report = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert not drifted_report.all_ok
    assert any(e.status == "drifted" for e in drifted_report.overlay_files)
    installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert installer.check_installation(target, _OVERLAY_DIR, patches_dir).all_ok is True

    # 6. --revert restores pre-existing file, deletes created files, cleans backup dir.
    rev = installer.revert_installation(target, patches_dir)
    assert len(rev["restored"]) == 1
    assert len(rev["removed"]) == 3
    assert existing_init.read_text(encoding="utf-8") == "# original placeholder\n"
    assert not worker_file.exists()
    assert not (target / installer.BACKUP_DIR_NAME).exists()


@pytest.mark.parametrize("prefer_patch_bin", [True, False])
def test_non_git_env_check_patch_apply_idempotent_revert_and_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefer_patch_bin: bool,
) -> None:
    target = tmp_path / "DeepInfer-turbo-nongit"
    env_check_path = target / "deepinfer_turbo" / "entrypoints" / "cli" / "env_check.py"
    env_check_path.parent.mkdir(parents=True)
    original_text = _make_probe4_env_check_content()
    env_check_path.write_text(original_text, encoding="utf-8")
    assert not (target / ".git").exists()

    # Check reports applicable before apply.
    rep_before = installer.check_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert not rep_before.all_ok
    assert any(
        p.patch_name == "0002-env-check-mooncake-store.patch" and p.status == "applicable"
        for p in rep_before.patches
    )

    # Apply overlay + real 0002-env-check-mooncake-store.patch on non-git dir.
    res1 = installer.apply_installation(
        target, _OVERLAY_DIR, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert "0002-env-check-mooncake-store.patch" in res1["patches_applied"]
    patched_text = env_check_path.read_text(encoding="utf-8")
    assert 'importlib.import_module("mooncake.store")' in patched_text
    assert 'return "mooncake.engine+store"' in patched_text

    # Verify backup manifest recorded patched original file.
    manifest_path = target / installer.BACKUP_DIR_NAME / installer.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "deepinfer_turbo/entrypoints/cli/env_check.py" in manifest["patched_files"]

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

    # Execute the patched check_transfer_engine function directly to verify runtime semantics.
    class EnvCheckError(RuntimeError):
        pass

    ns: dict[str, object] = {"ServeConfig": object, "EnvCheckError": EnvCheckError}
    exec(compile(patched_text, str(env_check_path), "exec"), ns)
    check_fn = ns["check_transfer_engine"]
    assert callable(check_fn)

    fake_mc = types.ModuleType("mooncake")
    fake_engine = types.ModuleType("mooncake.engine")
    fake_store = types.ModuleType("mooncake.store")
    monkeypatch.setitem(sys.modules, "mooncake", fake_mc)
    monkeypatch.setitem(sys.modules, "mooncake.engine", fake_engine)
    monkeypatch.delitem(sys.modules, "mooncake.store", raising=False)

    # 1) Neither PD nor kv_pool -> None
    assert check_fn(types.SimpleNamespace(is_pd=False, kv_pool=False, role="N")) is None
    # 2) PD without kv_pool -> "mooncake.engine"
    assert check_fn(types.SimpleNamespace(is_pd=True, kv_pool=False, role="P")) == "mooncake.engine"
    # 3) role=N with kv_pool=True and missing mooncake.store -> raises EnvCheckError
    with pytest.raises(EnvCheckError, match="mooncake.store"):
        check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N"))
    # 4) role=N with kv_pool=True and mooncake.store present -> "mooncake.engine+store"
    monkeypatch.setitem(sys.modules, "mooncake.store", fake_store)
    assert (
        check_fn(types.SimpleNamespace(is_pd=False, kv_pool=True, role="N"))
        == "mooncake.engine+store"
    )

    # Full revert restores env_check.py byte-for-byte and removes backup dir.
    rev = installer.revert_installation(
        target, _PATCHES_DIR, prefer_patch_bin=prefer_patch_bin
    )
    assert "0002-env-check-mooncake-store.patch" in rev["patches_reverted"]
    assert env_check_path.read_text(encoding="utf-8") == original_text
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
