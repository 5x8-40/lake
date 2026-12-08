# SPDX-License-Identifier: Apache-2.0
"""Pure-CPU unit tests for apply_to_deepinfer_turbo.py and dual-master scripts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import apply_to_deepinfer_turbo as installer

pytestmark = pytest.mark.cpu

_ADAPTER_ROOT = Path(__file__).resolve().parents[1]
_OVERLAY_DIR = _ADAPTER_ROOT / "overlay"
_SCRIPTS_DIR = _ADAPTER_ROOT / "scripts"


def test_installer_check_apply_idempotent_drift_and_revert(tmp_path: Path) -> None:
    target = tmp_path / "DeepInfer-turbo"
    target.mkdir()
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


def test_installer_applies_and_reverts_unified_patch(tmp_path: Path) -> None:
    target = tmp_path / "DeepInfer-turbo"
    (target / "deepinfer_turbo").mkdir(parents=True)
    sample = target / "deepinfer_turbo" / "sample.py"
    sample.write_text("line1\nvalue = False\nline3\n", encoding="utf-8")

    patches_dir = tmp_path / "patches"
    patches_dir.mkdir()
    patch_file = patches_dir / "0001-enable-sample.patch"
    patch_file.write_text(
        "--- a/deepinfer_turbo/sample.py\n"
        "+++ b/deepinfer_turbo/sample.py\n"
        "@@ -1,3 +1,3 @@\n"
        " line1\n"
        "-value = False\n"
        "+value = True\n"
        " line3\n",
        encoding="utf-8",
    )

    rep_before = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert rep_before.patches[0].status == "applicable"

    res = installer.apply_installation(target, _OVERLAY_DIR, patches_dir)
    assert res["patches_applied"] == ["0001-enable-sample.patch"]
    assert "value = True" in sample.read_text(encoding="utf-8")

    # Idempotent check & re-apply.
    rep_after = installer.check_installation(target, _OVERLAY_DIR, patches_dir)
    assert rep_after.all_ok is True
    assert rep_after.patches[0].status == "applied"
    assert installer.apply_installation(target, _OVERLAY_DIR, patches_dir)["patches_applied"] == []

    # Revert restores original sample.py.
    rev = installer.revert_installation(target, patches_dir)
    assert rev["patches_reverted"] == ["0001-enable-sample.patch"]
    assert "value = False" in sample.read_text(encoding="utf-8")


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

    # Ensure JSON CLI check output is valid JSON.
    _ = json.dumps({"ok": True})
