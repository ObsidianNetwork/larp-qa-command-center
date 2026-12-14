"""Title-agnostic LARP run triager (`play.log` + `telemetry.jsonl` + DRED op decoder)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import statistics as st
from typing import Any

from larp_qa import log_metrics, ops_summary

DRED_BREADCRUMB_OPS: dict[int, str] = {
    0: "SETMARKER",
    1: "BEGINEVENT",
    2: "ENDEVENT",
    3: "DRAWINSTANCED",
    4: "DRAWINDEXEDINSTANCED",
    5: "EXECUTEINDIRECT",
    6: "DISPATCH",
    7: "COPYBUFFERREGION",
    8: "COPYTEXTUREREGION",
    9: "COPYRESOURCE",
    10: "COPYTILES",
    11: "RESOLVESUBRESOURCE",
    12: "CLEARRENDERTARGETVIEW",
    13: "CLEARUNORDEREDACCESSVIEW",
    14: "CLEARDEPTHSTENCILVIEW",
    15: "RESOURCEBARRIER",
    16: "EXECUTEBUNDLE",
    17: "PRESENT",
    29: "BUILDRAYTRACINGACCELERATIONSTRUCTURE",
    30: "COPYRAYTRACINGACCELERATIONSTRUCTURE",
    31: "DISPATCHRAYS",
}

_CRASH_RE = re.compile(
    r"panicked at|fatal runtime error|0x887A0005|0x887A0006|0x887A0007|"
    r"DXGI_ERROR_DEVICE_REMOVED|DXGI_ERROR_DEVICE_HUNG|DXGI_ERROR_DEVICE_RESET|"
    r"\bdevice\s+removed\b|\bGPU\s+hang\b|STATUS_ACCESS_VIOLATION|0xC0000005",
    re.IGNORECASE,
)
_DRED_OP_RE = re.compile(r"\bbreadcrumb(?:_op)?\s*[=:]\s*(\d+)\b", re.IGNORECASE)
_ADVISORY_LINE_RE = re.compile(r"\[advisor\]|\blarp_gpu::advisor\b", re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def decode_dred_op(code: int) -> str:
    """Decode a D3D12_AUTO_BREADCRUMB_OP integer into its symbolic name."""
    return DRED_BREADCRUMB_OPS.get(int(code), f"OP_{int(code)}")


def triage_run(run_dir: str | Path) -> dict[str, Any]:
    """Summarize crash/TDR status, DRED breadcrumb ops, and `telemetry.jsonl` stats for a LARP/MiniXS run or log."""
    rdir = Path(run_dir)
    if not rdir.exists():
        raise FileNotFoundError(f"run_dir not found: {rdir}")

    crashes: list[str] = []
    dred_ops: list[dict[str, Any]] = []
    play_log = log_metrics.find_play_log(rdir)
    if play_log is not None and play_log.is_file():
        for ln in play_log.read_text(encoding="utf-8", errors="replace").splitlines():
            clean = _ANSI_RE.sub("", ln).strip()
            if _ADVISORY_LINE_RE.search(clean):
                continue
            m_cr = _CRASH_RE.search(clean)
            if m_cr and len(crashes) < 10:
                crashes.append(m_cr.group(0))
            for m_op in _DRED_OP_RE.finditer(clean):
                code = int(m_op.group(1))
                dred_ops.append({"code": code, "name": decode_dred_op(code)})

    fps_vals: list[float] = []
    draws_vals: list[float] = []
    vram_vals: list[float] = []
    shared_vals: list[float] = []
    dropped_sum = 0
    telem_path = rdir / "telemetry.jsonl" if rdir.is_dir() else rdir.parent / "telemetry.jsonl"
    if rdir.is_dir() and telem_path.is_file():
        for ln in telem_path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec.get("fps"), (int, float)):
                fps_vals.append(float(rec["fps"]))
            if isinstance(rec.get("draws"), (int, float)):
                draws_vals.append(float(rec["draws"]))
            if isinstance(rec.get("vram_mb"), (int, float)):
                vram_vals.append(float(rec["vram_mb"]))
            if isinstance(rec.get("shared_mb"), (int, float)):
                shared_vals.append(float(rec["shared_mb"]))
            if isinstance(rec.get("dropped"), (int, float)):
                dropped_sum += int(rec["dropped"])

    play_log_metrics = log_metrics.parse_play_log(rdir)
    ops_meta = ops_summary.find_ops_summary(rdir) if rdir.is_dir() else {"present": False}
    ok = len(crashes) == 0 and dropped_sum == 0
    return {
        "ok": ok,
        "run": rdir.name,
        "verdict": "PASS" if ok else "FAIL",
        "crash_count": len(crashes),
        "crash_signatures": crashes,
        "dred_breadcrumbs": dred_ops[:20],
        "telemetry": {
            "samples": len(fps_vals),
            "fps_med": round(st.median(fps_vals), 2) if fps_vals else None,
            "draws_med": round(st.median(draws_vals), 1) if draws_vals else None,
            "vram_mb_max": round(max(vram_vals), 1) if vram_vals else None,
            "shared_mb_max": round(max(shared_vals), 1) if shared_vals else None,
            "dropped_sum": dropped_sum,
        },
        "play_log": play_log_metrics,
        "ops_summary": ops_meta,
    }
