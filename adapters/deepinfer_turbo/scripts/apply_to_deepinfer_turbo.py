#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Idempotent overlay and patch installer/checker for DeepInfer-turbo.

Copies Apache 2.0 drop-in modules from ``adapters/deepinfer_turbo/overlay/``
into a target ``DeepInfer-turbo`` directory (default ``/opt/DeepInfer-turbo``),
optionally applies any unified diffs in ``adapters/deepinfer_turbo/patches/``,
and supports ``--check`` and full ``--revert`` using a manifest backup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

BACKUP_DIR_NAME = ".deepinfer-turbo-kvcm-backup"
MANIFEST_NAME = "manifest.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_overlay_files(overlay_dir: Path) -> list[Path]:
    if not overlay_dir.is_dir():
        return []
    files: list[Path] = []
    for p in sorted(overlay_dir.rglob("*")):
        if not p.is_file():
            continue
        if "__pycache__" in p.parts or p.suffix == ".pyc":
            continue
        files.append(p.relative_to(overlay_dir))
    return files


def _iter_patch_files(patches_dir: Path) -> list[Path]:
    if not patches_dir.is_dir():
        return []
    return sorted(p for p in patches_dir.glob("*.patch") if p.is_file())


@dataclass
class CheckEntry:
    rel_path: str
    status: str  # "ok" | "missing" | "drifted"


@dataclass
class PatchCheckEntry:
    patch_name: str
    status: str  # "applied" | "applicable" | "conflict"


@dataclass
class CheckReport:
    target: str
    overlay_files: list[CheckEntry]
    patches: list[PatchCheckEntry]

    @property
    def all_ok(self) -> bool:
        files_ok = all(e.status == "ok" for e in self.overlay_files)
        patches_ok = all(p.status == "applied" for p in self.patches)
        return files_ok and patches_ok


def _probe_patch_status(target_dir: Path, patch_file: Path) -> str:
    """Check whether *patch_file* is already applied, applicable, or conflicting."""
    # Try reverse dry-run first: if reverse succeeds, patch is already applied.
    rev = subprocess.run(
        ["patch", "--dry-run", "-p1", "-R", "-N", "-i", str(patch_file)],
        cwd=str(target_dir),
        capture_output=True,
        text=True,
    )
    if rev.returncode == 0:
        return "applied"
    fwd = subprocess.run(
        ["patch", "--dry-run", "-p1", "-N", "-i", str(patch_file)],
        cwd=str(target_dir),
        capture_output=True,
        text=True,
    )
    if fwd.returncode == 0:
        return "applicable"
    return "conflict"


def check_installation(
    target_dir: Path,
    overlay_dir: Path,
    patches_dir: Path,
) -> CheckReport:
    file_entries: list[CheckEntry] = []
    for rel in _iter_overlay_files(overlay_dir):
        src = overlay_dir / rel
        dst = target_dir / rel
        if not dst.is_file():
            file_entries.append(CheckEntry(str(rel), "missing"))
        elif _sha256_file(src) == _sha256_file(dst):
            file_entries.append(CheckEntry(str(rel), "ok"))
        else:
            file_entries.append(CheckEntry(str(rel), "drifted"))

    patch_entries: list[PatchCheckEntry] = []
    for pf in _iter_patch_files(patches_dir):
        status = _probe_patch_status(target_dir, pf)
        patch_entries.append(PatchCheckEntry(pf.name, status))

    return CheckReport(
        target=str(target_dir),
        overlay_files=file_entries,
        patches=patch_entries,
    )


def apply_installation(
    target_dir: Path,
    overlay_dir: Path,
    patches_dir: Path,
) -> dict[str, list[str]]:
    """Idempotently install overlay files and optional patches with backup manifest."""
    if not target_dir.is_dir():
        raise FileNotFoundError(f"target directory does not exist: {target_dir}")

    backup_dir = target_dir / BACKUP_DIR_NAME
    manifest_path = backup_dir / MANIFEST_NAME
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {
            "created_files": [],
            "overwritten_files": [],
            "applied_patches": [],
        }

    created_set = set(manifest["created_files"])
    overwritten_set = set(manifest["overwritten_files"])
    applied_patches = list(manifest["applied_patches"])

    copied: list[str] = []
    unchanged: list[str] = []
    patches_done: list[str] = []

    for rel in _iter_overlay_files(overlay_dir):
        rel_str = str(rel)
        src = overlay_dir / rel
        dst = target_dir / rel

        if dst.is_file() and _sha256_file(src) == _sha256_file(dst):
            unchanged.append(rel_str)
            continue

        if dst.is_file():
            if rel_str not in created_set and rel_str not in overwritten_set:
                bak_file = backup_dir / "files" / rel
                bak_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bak_file)
                overwritten_set.add(rel_str)
        else:
            if rel_str not in overwritten_set:
                created_set.add(rel_str)

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel_str)

    for pf in _iter_patch_files(patches_dir):
        status = _probe_patch_status(target_dir, pf)
        if status == "applied":
            continue
        if status != "applicable":
            raise RuntimeError(f"patch conflict for {pf.name} against {target_dir}")
        res = subprocess.run(
            ["patch", "-p1", "-N", "-i", str(pf)],
            cwd=str(target_dir),
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"failed to apply patch {pf.name}: {res.stderr or res.stdout}")
        if pf.name not in applied_patches:
            applied_patches.append(pf.name)
        patches_done.append(pf.name)

    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest["created_files"] = sorted(created_set)
    manifest["overwritten_files"] = sorted(overwritten_set)
    manifest["applied_patches"] = applied_patches
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    return {
        "copied": copied,
        "unchanged": unchanged,
        "patches_applied": patches_done,
    }


def revert_installation(
    target_dir: Path,
    patches_dir: Path,
) -> dict[str, list[str]]:
    """Revert overlay files and applied patches recorded in the backup manifest."""
    backup_dir = target_dir / BACKUP_DIR_NAME
    manifest_path = backup_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return {"removed": [], "restored": [], "patches_reverted": []}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    removed: list[str] = []
    restored: list[str] = []
    patches_reverted: list[str] = []

    # Reverse patches in reverse application order.
    for patch_name in reversed(manifest.get("applied_patches", [])):
        pf = patches_dir / patch_name
        if not pf.is_file():
            continue
        if _probe_patch_status(target_dir, pf) == "applied":
            res = subprocess.run(
                ["patch", "-p1", "-R", "-N", "-i", str(pf)],
                cwd=str(target_dir),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"failed to revert patch {patch_name}: {res.stderr or res.stdout}"
                )
            patches_reverted.append(patch_name)

    # Restore overwritten files from backup.
    for rel_str in manifest.get("overwritten_files", []):
        bak_file = backup_dir / "files" / rel_str
        dst = target_dir / rel_str
        if bak_file.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bak_file, dst)
            restored.append(rel_str)

    # Remove newly created files and prune empty parent directories up to target_dir.
    for rel_str in manifest.get("created_files", []):
        dst = target_dir / rel_str
        if dst.is_file():
            dst.unlink()
            removed.append(rel_str)
        parent = dst.parent
        while parent != target_dir and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    shutil.rmtree(backup_dir, ignore_errors=True)
    return {
        "removed": removed,
        "restored": restored,
        "patches_reverted": patches_reverted,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    adapter_root = Path(__file__).resolve().parents[1]
    p = argparse.ArgumentParser(
        description="Idempotent DeepInfer-turbo L2 KVCM overlay/patch installer."
    )
    p.add_argument(
        "--target",
        type=Path,
        default=Path("/opt/DeepInfer-turbo"),
        help="Target DeepInfer-turbo installation root (default: /opt/DeepInfer-turbo)",
    )
    p.add_argument(
        "--overlay",
        type=Path,
        default=adapter_root / "overlay",
        help="Source overlay directory",
    )
    p.add_argument(
        "--patches",
        type=Path,
        default=adapter_root / "patches",
        help="Optional directory of unified *.patch files",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check installation status only")
    mode.add_argument("--apply", action="store_true", help="Apply overlay and patches (default)")
    mode.add_argument("--revert", action="store_true", help="Revert overlay and patches")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check:
        report = check_installation(args.target, args.overlay, args.patches)
        if args.json:
            print(json.dumps(asdict(report), indent=2))
        else:
            print(f"[CHECK] target={report.target}")
            for entry in report.overlay_files:
                print(f"  file  [{entry.status:8s}] {entry.rel_path}")
            for p_entry in report.patches:
                print(f"  patch [{p_entry.status:10s}] {p_entry.patch_name}")
            print(f"[CHECK] result={'OK' if report.all_ok else 'NEEDS_APPLY'}")
        return 0 if report.all_ok else 1

    if args.revert:
        result = revert_installation(args.target, args.patches)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"[REVERT] removed={len(result['removed'])}, "
                f"restored={len(result['restored'])}, "
                f"patches_reverted={len(result['patches_reverted'])}"
            )
        return 0

    result = apply_installation(args.target, args.overlay, args.patches)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[APPLY] copied={len(result['copied'])}, "
            f"unchanged={len(result['unchanged'])}, "
            f"patches_applied={len(result['patches_applied'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
