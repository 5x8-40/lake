#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Idempotent overlay and patch installer/checker for DeepInfer-turbo.

Works cleanly on non-git target directories (such as ``/opt/DeepInfer-turbo``
inside container images where ``.git`` is absent):
- Copies Apache 2.0 drop-in modules from ``adapters/deepinfer_turbo/overlay/``.
- Applies unified diffs from ``adapters/deepinfer_turbo/patches/`` using GNU
  ``patch -p1`` when available, with a pure-Python unified-diff fallback when
  the ``patch`` binary is absent.
- Records every created, overwritten, and patched file in a backup manifest
  under ``<target>/.deepinfer-turbo-kvcm-backup/`` for deterministic
  ``--check``, idempotent ``--apply``, and byte-exact ``--revert``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

BACKUP_DIR_NAME = ".deepinfer-turbo-kvcm-backup"
MANIFEST_NAME = "manifest.json"

_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)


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


# ---------------------------------------------------------------------------
# Pure-Python unified diff parser / applier (zero .git / patch binary needed)
# ---------------------------------------------------------------------------


@dataclass
class _DiffHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[tuple[str, str]]  # (tag in {' ', '-', '+'}, line_with_nl)


@dataclass
class _FilePatch:
    old_path: str
    new_path: str
    hunks: list[_DiffHunk]

    @property
    def target_relpath(self) -> str:
        raw = self.new_path if self.new_path != "/dev/null" else self.old_path
        # Strip -p1 prefix (e.g. a/ or b/).
        if "/" in raw:
            return raw.split("/", 1)[1]
        return raw


def _strip_header_path(raw: str) -> str:
    # Header format: "--- a/path/to/file\t2026-..." or "--- a/path/to/file"
    token = raw.split("\t", 1)[0].strip()
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        token = token[1:-1]
    return token


def parse_unified_diff(text: str) -> list[_FilePatch]:
    """Parse a standard unified diff into a list of ``_FilePatch`` objects."""
    raw_lines = text.splitlines(keepends=True)
    idx = 0
    n = len(raw_lines)
    file_patches: list[_FilePatch] = []

    while idx < n:
        line = raw_lines[idx]
        if line.startswith("--- ") and idx + 1 < n and raw_lines[idx + 1].startswith("+++ "):
            old_path = _strip_header_path(line[4:])
            new_path = _strip_header_path(raw_lines[idx + 1][4:])
            idx += 2
            hunks: list[_DiffHunk] = []
            while idx < n:
                hline = raw_lines[idx]
                m = _HUNK_HEADER_RE.match(hline)
                if not m:
                    if hline.startswith("--- ") or hline.startswith("diff --git "):
                        break
                    idx += 1
                    continue
                old_start = int(m.group(1))
                old_count = int(m.group(2)) if m.group(2) is not None else 1
                new_start = int(m.group(3))
                new_count = int(m.group(4)) if m.group(4) is not None else 1
                idx += 1

                hunk_lines: list[tuple[str, str]] = []
                seen_old = 0
                seen_new = 0
                while idx < n and (seen_old < old_count or seen_new < new_count):
                    cur = raw_lines[idx]
                    if cur.startswith("\\ No newline at end of file"):
                        if hunk_lines:
                            tag, prev = hunk_lines[-1]
                            hunk_lines[-1] = (tag, prev.rstrip("\r\n"))
                        idx += 1
                        continue
                    if not cur:
                        break
                    tag = cur[0]
                    if tag == " ":
                        hunk_lines.append((" ", cur[1:]))
                        seen_old += 1
                        seen_new += 1
                    elif tag == "-":
                        hunk_lines.append(("-", cur[1:]))
                        seen_old += 1
                    elif tag == "+":
                        hunk_lines.append(("+", cur[1:]))
                        seen_new += 1
                    elif cur in ("\n", "\r\n"):
                        # Tolerate stripped empty context line.
                        hunk_lines.append((" ", cur))
                        seen_old += 1
                        seen_new += 1
                    else:
                        break
                    idx += 1

                # Consume trailing "\ No newline at end of file" right after hunk end.
                if idx < n and raw_lines[idx].startswith("\\ No newline at end of file"):
                    if hunk_lines:
                        tag, prev = hunk_lines[-1]
                        hunk_lines[-1] = (tag, prev.rstrip("\r\n"))
                    idx += 1

                hunks.append(
                    _DiffHunk(
                        old_start=old_start,
                        old_count=old_count,
                        new_start=new_start,
                        new_count=new_count,
                        lines=hunk_lines,
                    )
                )
            file_patches.append(_FilePatch(old_path=old_path, new_path=new_path, hunks=hunks))
        else:
            idx += 1

    return file_patches


def _apply_hunks_to_lines(
    src_lines: list[str],
    hunks: list[_DiffHunk],
    *,
    reverse: bool = False,
) -> list[str] | None:
    """Apply *hunks* to *src_lines*; return updated lines or None on mismatch."""
    lines = list(src_lines)
    delta = 0

    for hunk in hunks:
        if not reverse:
            expected = [txt for tag, txt in hunk.lines if tag in (" ", "-")]
            replacement = [txt for tag, txt in hunk.lines if tag in (" ", "+")]
            hint = max(0, hunk.old_start - 1 + delta)
        else:
            expected = [txt for tag, txt in hunk.lines if tag in (" ", "+")]
            replacement = [txt for tag, txt in hunk.lines if tag in (" ", "-")]
            hint = max(0, hunk.new_start - 1 + delta)

        exp_len = len(expected)
        match_pos: int | None = None

        if hint + exp_len <= len(lines) and lines[hint : hint + exp_len] == expected:
            match_pos = hint
        else:
            # Search outward from hint to tolerate line-number drift from other edits.
            max_offset = len(lines)
            for dist in range(1, max_offset + 1):
                for cand in (hint - dist, hint + dist):
                    if 0 <= cand and cand + exp_len <= len(lines):
                        if lines[cand : cand + exp_len] == expected:
                            match_pos = cand
                            break
                if match_pos is not None:
                    break

        if match_pos is None:
            return None

        lines[match_pos : match_pos + exp_len] = replacement
        delta += len(replacement) - exp_len

    return lines


def _python_apply_patch(
    target_dir: Path,
    patch_file: Path,
    *,
    reverse: bool = False,
    dry_run: bool = False,
) -> bool:
    """Apply or dry-run a unified diff purely in Python (no git / patch binary)."""
    file_patches = parse_unified_diff(patch_file.read_text(encoding="utf-8"))
    if not file_patches:
        return False

    staged_writes: list[tuple[Path, str]] = []
    for fp in file_patches:
        dst = target_dir / fp.target_relpath
        if not dst.is_file():
            return False
        src_lines = dst.read_text(encoding="utf-8").splitlines(keepends=True)
        updated = _apply_hunks_to_lines(src_lines, fp.hunks, reverse=reverse)
        if updated is None:
            return False
        staged_writes.append((dst, "".join(updated)))

    if not dry_run:
        for dst, content in staged_writes:
            dst.write_text(content, encoding="utf-8")
    return True


def _patch_target_relpaths(patch_file: Path) -> list[str]:
    return [
        fp.target_relpath
        for fp in parse_unified_diff(patch_file.read_text(encoding="utf-8"))
    ]


def _has_patch_binary() -> bool:
    return shutil.which("patch") is not None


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


def _probe_patch_status(
    target_dir: Path,
    patch_file: Path,
    *,
    prefer_patch_bin: bool = True,
) -> str:
    """Check whether *patch_file* is already applied, applicable, or conflicting."""
    if prefer_patch_bin and _has_patch_binary():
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

    if _python_apply_patch(target_dir, patch_file, reverse=True, dry_run=True):
        return "applied"
    if _python_apply_patch(target_dir, patch_file, reverse=False, dry_run=True):
        return "applicable"
    return "conflict"


def _run_apply_patch(
    target_dir: Path,
    patch_file: Path,
    *,
    reverse: bool = False,
    prefer_patch_bin: bool = True,
) -> None:
    if prefer_patch_bin and _has_patch_binary():
        cmd = ["patch", "-p1", "-N"]
        if reverse:
            cmd.append("-R")
        cmd.extend(["-i", str(patch_file)])
        res = subprocess.run(
            cmd,
            cwd=str(target_dir),
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            op = "revert" if reverse else "apply"
            raise RuntimeError(
                f"failed to {op} patch {patch_file.name}: {res.stderr or res.stdout}"
            )
        return

    ok = _python_apply_patch(target_dir, patch_file, reverse=reverse, dry_run=False)
    if not ok:
        op = "revert" if reverse else "apply"
        raise RuntimeError(
            f"pure-Python fallback failed to {op} patch {patch_file.name} against {target_dir}"
        )


def check_installation(
    target_dir: Path,
    overlay_dir: Path,
    patches_dir: Path,
    *,
    prefer_patch_bin: bool = True,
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
        status = _probe_patch_status(target_dir, pf, prefer_patch_bin=prefer_patch_bin)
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
    *,
    prefer_patch_bin: bool = True,
) -> dict[str, list[str]]:
    """Idempotently install overlay files and patches on a git or non-git target."""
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
            "patched_files": [],
            "applied_patches": [],
        }

    created_set = set(manifest.get("created_files", []))
    overwritten_set = set(manifest.get("overwritten_files", []))
    patched_files_set = set(manifest.get("patched_files", []))
    applied_patches = list(manifest.get("applied_patches", []))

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
        status = _probe_patch_status(target_dir, pf, prefer_patch_bin=prefer_patch_bin)
        if status == "applied":
            continue
        if status != "applicable":
            raise RuntimeError(f"patch conflict for {pf.name} against {target_dir}")

        # Back up original target files before patching so --revert is always exact.
        for rel_str in _patch_target_relpaths(pf):
            src_file = target_dir / rel_str
            if src_file.is_file() and rel_str not in patched_files_set:
                bak_file = backup_dir / "patched" / rel_str
                bak_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, bak_file)
                patched_files_set.add(rel_str)

        _run_apply_patch(target_dir, pf, reverse=False, prefer_patch_bin=prefer_patch_bin)
        if pf.name not in applied_patches:
            applied_patches.append(pf.name)
        patches_done.append(pf.name)

    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest["created_files"] = sorted(created_set)
    manifest["overwritten_files"] = sorted(overwritten_set)
    manifest["patched_files"] = sorted(patched_files_set)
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
    *,
    prefer_patch_bin: bool = True,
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

    patched_files_restored: set[str] = set()
    # Prefer restoring backed-up pre-patch originals for guaranteed byte-exact revert.
    for rel_str in manifest.get("patched_files", []):
        bak_file = backup_dir / "patched" / rel_str
        dst = target_dir / rel_str
        if bak_file.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bak_file, dst)
            restored.append(rel_str)
            patched_files_restored.add(rel_str)

    # Reverse any applied patches whose targets were not already restored from backup.
    for patch_name in reversed(manifest.get("applied_patches", [])):
        pf = patches_dir / patch_name
        if not pf.is_file():
            if patched_files_restored:
                patches_reverted.append(patch_name)
            continue
        targets = set(_patch_target_relpaths(pf))
        if targets and targets.issubset(patched_files_restored):
            patches_reverted.append(patch_name)
            continue
        if _probe_patch_status(target_dir, pf, prefer_patch_bin=prefer_patch_bin) == "applied":
            _run_apply_patch(target_dir, pf, reverse=True, prefer_patch_bin=prefer_patch_bin)
            patches_reverted.append(patch_name)

    # Restore overwritten overlay files from backup.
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
