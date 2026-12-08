"""Title-agnostic local GPU adapter & remote offload worker profile configuration.

Keeps user-specific hostnames, adapters, and SSH targets strictly in an external
JSON file (default `~/.config/larp-qa/workers.json`) outside any git repo.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

VALID_KINDS = frozenset({"local_gpu", "ssh_offload"})


def default_workers_path() -> Path:
    return Path.home() / ".config" / "larp-qa" / "workers.json"


def validate_worker_profile(name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one worker/adapter profile."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("worker name must be non-empty")
    kind = str(spec.get("kind") or "").strip().lower()
    if kind not in VALID_KINDS:
        raise ValueError(f"invalid worker kind {kind!r}: expected one of {sorted(VALID_KINDS)}")
    caps = [str(c).strip() for c in (spec.get("capabilities") or []) if str(c).strip()]
    out: dict[str, Any] = {
        "name": clean_name,
        "kind": kind,
        "capabilities": caps,
        "notes": str(spec.get("notes") or "").strip()[:200],
    }
    if kind == "local_gpu":
        out["adapter"] = str(spec.get("adapter") or "").strip()
        out["allow_game_run"] = bool(spec.get("allow_game_run", True))
    else:
        host = str(spec.get("ssh_host") or "").strip()
        if not host:
            raise ValueError(f"ssh_offload worker {clean_name!r} requires ssh_host")
        out["ssh_host"] = host
        out["allow_game_run"] = False
    return out


def load_workers(path: str | Path | None = None) -> dict[str, Any]:
    """Load external `workers.json` if present; returns empty clean list when unconfigured."""
    wp = Path(path) if path else default_workers_path()
    if not wp.is_file():
        return {"ok": True, "configured": False, "path": str(wp), "workers": []}
    try:
        raw = json.loads(wp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "configured": True, "path": str(wp), "error": str(exc), "workers": []}

    rows = raw.get("workers", {})
    out: list[dict[str, Any]] = []
    if isinstance(rows, dict):
        for name, spec in rows.items():
            if isinstance(spec, dict):
                out.append(validate_worker_profile(name, spec))
    elif isinstance(rows, list):
        for spec in rows:
            if isinstance(spec, dict):
                out.append(validate_worker_profile(str(spec.get("name") or ""), spec))
    return {"ok": True, "configured": True, "path": str(wp), "workers": out}
