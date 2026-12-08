"""Compact JSON summary generator for large `frame-*-ops.txt` GPU op traces (<200 KB)."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

_FMT_RE = re.compile(r"\b(DXGI_FORMAT_[A-Z0-9_]+)\b")
_HASH_RE = re.compile(r"\b([0-9a-f]{16})\b")
_DISPATCH_DIM_RE = re.compile(r"\bDispatch\w*\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", re.IGNORECASE)
_DRAW_LINE_RE = re.compile(r"\b(?:DrawInstanced|DrawIndexedInstanced|ExecuteIndirect)\b", re.IGNORECASE)
_DISPATCH_LINE_RE = re.compile(r"\bDispatch(?:Rays|Mesh|Indirect)?\b", re.IGNORECASE)
_DISPATCH_RAYS_RE = re.compile(r"\bDispatchRays\b", re.IGNORECASE)
_BARRIER_RE = re.compile(r"\b(?:ResourceBarrier|Barrier)\b", re.IGNORECASE)
_COPY_RE = re.compile(r"\bCopy(?:BufferRegion|TextureRegion|Resource|Tiles)\b", re.IGNORECASE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def summarize_ops_log(
    ops_path: str | Path,
    *,
    out_json: str | Path | None = None,
    max_bytes: int = 200_000,
) -> dict[str, Any]:
    """Stream-summarize a `frame-*-ops.txt` capture trace into a compact `< max_bytes` JSON manifest."""
    src = Path(ops_path)
    if not src.is_file():
        raise FileNotFoundError(f"ops log not found: {src}")

    h = hashlib.sha256()
    total_lines = 0
    op_lines = 0
    draws = 0
    dispatches = 0
    dispatch_rays = 0
    barriers = 0
    copies = 0
    fmt_counts: Counter[str] = Counter()
    hash_counts: Counter[str] = Counter()
    dispatch_dims: Counter[str] = Counter()
    dispatch_samples: list[dict[str, Any]] = []

    with src.open("rb") as fh:
        for idx, raw_line in enumerate(fh, start=1):
            h.update(raw_line)
            total_lines += 1
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            is_op = False
            if _DRAW_LINE_RE.search(line):
                draws += 1
                is_op = True
            if _DISPATCH_LINE_RE.search(line):
                dispatches += 1
                is_op = True
                if _DISPATCH_RAYS_RE.search(line):
                    dispatch_rays += 1
                dm = _DISPATCH_DIM_RE.search(line)
                if dm:
                    dim_key = f"{dm.group(1)}x{dm.group(2)}x{dm.group(3)}"
                    dispatch_dims[dim_key] += 1
                    if len(dispatch_samples) < 40:
                        dispatch_samples.append({
                            "line": idx,
                            "dims": [int(dm.group(1)), int(dm.group(2)), int(dm.group(3))],
                            "snippet": line[:140],
                        })
            if _BARRIER_RE.search(line):
                barriers += 1
                is_op = True
            if _COPY_RE.search(line):
                copies += 1
                is_op = True
            if is_op:
                op_lines += 1
            for fmt in _FMT_RE.findall(line):
                fmt_counts[fmt] += 1
            for sh in _HASH_RE.findall(line):
                hash_counts[sh] += 1

    payload: dict[str, Any] = {
        "ok": True,
        "schema": 1,
        "timestamp_utc": _utc_now(),
        "source_file": src.name,
        "source_bytes": src.stat().st_size,
        "source_sha256": h.hexdigest(),
        "counts": {
            "total_lines": total_lines,
            "op_lines": op_lines,
            "draws": draws,
            "dispatches": dispatches,
            "dispatch_rays": dispatch_rays,
            "barriers": barriers,
            "copies": copies,
            "unique_shader_hashes": len(hash_counts),
        },
        "dxgi_formats": dict(fmt_counts.most_common(32)),
        "top_dispatch_dims": dict(dispatch_dims.most_common(24)),
        "top_shader_hashes": dict(hash_counts.most_common(32)),
        "sample_dispatches": dispatch_samples,
    }

    encoded = json.dumps(payload, indent=2).encode("utf-8")
    while len(encoded) >= max_bytes and (payload["sample_dispatches"] or payload["top_shader_hashes"]):
        if payload["sample_dispatches"]:
            payload["sample_dispatches"] = payload["sample_dispatches"][: max(0, len(payload["sample_dispatches"]) // 2)]
        else:
            items = list(payload["top_shader_hashes"].items())
            payload["top_shader_hashes"] = dict(items[: len(items) // 2])
        encoded = json.dumps(payload, indent=2).encode("utf-8")

    payload["summary_bytes"] = len(encoded)
    if out_json is not None:
        dst = Path(out_json)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        payload["out_json"] = str(dst)
    return payload


def find_ops_summary(run_dir: str | Path) -> dict[str, Any] | None:
    """Load `ops_summary.json` inside `run_dir` if present."""
    p = Path(run_dir) / "ops_summary.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
