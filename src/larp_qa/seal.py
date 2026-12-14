"""Sealed LARP build verification with configurable `mimalloc` policy."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

MIMALLOC_POLICIES = ("forbid", "allow", "require")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_seal(
    seal_dir: str | Path,
    *,
    mimalloc_policy: str | None = None,
) -> dict[str, Any]:
    """Validate `larp-seal.json`, `bin/larp.exe` SHA-256, `shader-replace` count, and `mimalloc` policy."""
    sdir = Path(seal_dir)
    errors: list[str] = []
    warnings: list[str] = []
    if sdir.is_file():
        seal_file = sdir
        sdir = sdir.parent
    else:
        seal_file = sdir / "larp-seal.json"
    checks: dict[str, Any] = {"seal_dir": str(sdir)}
    if not seal_file.is_file():
        return {"ok": False, "errors": [f"missing {seal_file}"], "warnings": warnings, "checks": checks}

    try:
        data = json.loads(seal_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "errors": [f"invalid larp-seal.json: {exc}"], "warnings": warnings, "checks": checks}

    eff_policy = (mimalloc_policy or data.get("mimalloc_policy") or "allow").strip().lower()
    if eff_policy not in MIMALLOC_POLICIES:
        return {"ok": False, "errors": [f"invalid mimalloc_policy: {eff_policy!r}"], "warnings": warnings, "checks": checks}
    checks["mimalloc_policy"] = eff_policy
    checks["tag"] = data.get("tag")
    checks["commit_sha"] = data.get("commit_sha")

    exe_path = Path(data.get("executable") or (sdir / "bin" / "larp.exe"))
    exe_label = exe_path.name
    if not exe_path.is_file():
        errors.append(f"missing {exe_label} at {exe_path}")
    else:
        actual_sha = sha256_file(exe_path)
        checks["executable_sha256"] = actual_sha
        expected_sha = data.get("executable_sha256")
        if expected_sha and actual_sha != expected_sha:
            errors.append(f"{exe_label} SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")
        mi_hits = exe_path.read_bytes().count(b"mi_malloc")
        checks["mi_malloc_imports"] = mi_hits
        if eff_policy == "forbid" and mi_hits > 0:
            errors.append(f"{exe_label} contains {mi_hits} mi_malloc references (policy=forbid)")
        elif eff_policy == "require" and mi_hits == 0:
            errors.append(f"{exe_label} contains 0 mi_malloc references (policy=require)")

    sr_dir = sdir / "bin" / "shader-replace"
    dxil_count = len(list(sr_dir.glob("*.dxil"))) if sr_dir.is_dir() else 0
    checks["shader_replace_count"] = dxil_count
    expected_sr = data.get("shader_replace_count")
    if expected_sr is not None and dxil_count != int(expected_sr):
        warnings.append(f"shader-replace dxil count {dxil_count} != seal {expected_sr}")

    return {"ok": not errors, "errors": errors, "warnings": warnings, "checks": checks}
