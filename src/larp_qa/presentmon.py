"""Standalone PresentMon 2.x CSV frame-pacing & before/after PR comparator.

Computes windowed FPS mean, 1% / 0.1% lows, FrameTime p50 / p90 / p99 / p999 / max,
hitch stalls (>150 ms and >250 ms per minute), and CPU-busy vs GPU-busy split.
"""

from __future__ import annotations

import csv
import math
import statistics as st
from pathlib import Path
from typing import Any

STALL_MS = (150.0, 250.0)


def _float_or_none(raw: str | None) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _pick(row: dict[str, str], *names: str) -> float | None:
    for name in names:
        if name in row:
            v = _float_or_none(row[name])
            if v is not None:
                return v
    return None


def find_presentmon_csv(run_or_csv: str | Path) -> Path:
    """Resolve a PresentMon CSV path or a run directory containing `presentmon.csv`."""
    p = Path(run_or_csv)
    if p.is_file():
        return p
    if p.is_dir():
        direct = p / "presentmon.csv"
        if direct.is_file():
            return direct
        admin = p.parent / f"{p.name}-presentmon-admin.csv"
        if admin.is_file():
            return admin
        csvs = sorted(p.glob("*presentmon*.csv"))
        if csvs:
            return csvs[0]
    raise FileNotFoundError(f"no PresentMon CSV found for {p}")


def load_presentmon_csv(path: str | Path) -> list[dict[str, float | None]]:
    """Parse a PresentMon 1.x / 2.x CSV into rows with `s` (sec), `ft`, `cpu`, `gpu` (ms)."""
    csv_path = find_presentmon_csv(path)
    rows: list[dict[str, float | None]] = []
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or ())
        if cols & {"CPUStartTimeInSeconds", "TimeInSeconds"}:
            t_scale = 1.0
        elif cols & {"CPUStartTimeInMs", "TimeInMs", "CPUStartTime"}:
            t_scale = 0.001
        else:
            t_scale = 1.0

        for raw in reader:
            t_raw = _pick(raw, "CPUStartTimeInSeconds", "TimeInSeconds", "CPUStartTimeInMs", "TimeInMs", "CPUStartTime")
            ft = _pick(raw, "FrameTime", "MsBetweenPresents", "msBetweenPresents")
            if t_raw is None or ft is None or ft <= 0.0:
                continue
            cpu = _pick(raw, "CPUBusy", "MsCPUBusy", "msCPUBusy")
            gpu = _pick(raw, "GPUBusy", "MsGPUBusy", "msGPUBusy")
            rows.append({"t": t_raw * t_scale, "ft": ft, "cpu": cpu, "gpu": gpu})

    if rows:
        t0 = float(rows[0]["t"] or 0.0)
        for r in rows:
            r["s"] = float(r["t"] or 0.0) - t0
    return rows


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _low_fps(sorted_ft: list[float], tail_frac: float) -> float:
    if not sorted_ft:
        return 0.0
    k = max(1, int(math.ceil(len(sorted_ft) * tail_frac)))
    slow = sorted_ft[-k:]
    mean_ms = sum(slow) / len(slow)
    return round(1000.0 / mean_ms, 2) if mean_ms > 0 else 0.0


def summarize_rows(
    rows: list[dict[str, float | None]],
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
) -> dict[str, Any]:
    """Compute PresentMon frame-pacing metrics over `[from_s, to_s]`."""
    win = [
        r for r in rows
        if float(r.get("s") or 0.0) >= from_s and (to_s is None or float(r.get("s") or 0.0) <= to_s)
    ]
    if not win:
        return {
            "frames": 0,
            "span_s": 0.0,
            "fps_mean": None,
            "fps_1pct_low": None,
            "fps_0_1pct_low": None,
            "ft_p50_ms": None,
            "ft_p90_ms": None,
            "ft_p99_ms": None,
            "ft_p999_ms": None,
            "ft_max_ms": None,
            "stalls_150ms": 0,
            "stalls_250ms": 0,
            "stalls_150_per_min": 0.0,
            "stalls_250_per_min": 0.0,
            "cpu_busy_med_ms": None,
            "gpu_busy_med_ms": None,
            "gpu_bound_pct": None,
        }

    fts = sorted(float(r["ft"]) for r in win if r["ft"] is not None)
    total_ms = sum(fts)
    span_min = max(total_ms / 60_000.0, 1e-6)
    st150 = sum(1 for v in fts if v >= STALL_MS[0])
    st250 = sum(1 for v in fts if v >= STALL_MS[1])

    cpus = [float(r["cpu"]) for r in win if r["cpu"] is not None]
    gpus = [float(r["gpu"]) for r in win if r["gpu"] is not None]
    both = [(float(r["cpu"]), float(r["gpu"])) for r in win if r["cpu"] is not None and r["gpu"] is not None]
    gpu_bound = round(100.0 * sum(1 for c, g in both if g >= c) / len(both), 1) if both else None

    return {
        "frames": len(fts),
        "span_s": round(total_ms / 1000.0, 2),
        "fps_mean": round(1000.0 * len(fts) / total_ms, 2) if total_ms > 0 else 0.0,
        "fps_1pct_low": _low_fps(fts, 0.01),
        "fps_0_1pct_low": _low_fps(fts, 0.001),
        "ft_p50_ms": round(_percentile(fts, 50.0), 2),
        "ft_p90_ms": round(_percentile(fts, 90.0), 2),
        "ft_p99_ms": round(_percentile(fts, 99.0), 2),
        "ft_p999_ms": round(_percentile(fts, 99.9), 2),
        "ft_max_ms": round(fts[-1], 2),
        "stalls_150ms": st150,
        "stalls_250ms": st250,
        "stalls_150_per_min": round(st150 / span_min, 2),
        "stalls_250_per_min": round(st250 / span_min, 2),
        "cpu_busy_med_ms": round(st.median(cpus), 2) if cpus else None,
        "gpu_busy_med_ms": round(st.median(gpus), 2) if gpus else None,
        "gpu_bound_pct": gpu_bound,
    }


def compare_runs(
    base_path: str | Path,
    head_path: str | Path,
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
) -> dict[str, Any]:
    """Compare before (`base_path`) vs after (`head_path`) PresentMon CSVs over the same window."""
    base = summarize_rows(load_presentmon_csv(base_path), from_s=from_s, to_s=to_s)
    head = summarize_rows(load_presentmon_csv(head_path), from_s=from_s, to_s=to_s)
    delta: dict[str, float | None] = {}
    for k in (
        "fps_mean",
        "fps_1pct_low",
        "fps_0_1pct_low",
        "ft_p50_ms",
        "ft_p90_ms",
        "ft_p99_ms",
        "ft_p999_ms",
        "ft_max_ms",
        "stalls_150_per_min",
        "stalls_250_per_min",
    ):
        bv, hv = base.get(k), head.get(k)
        delta[k] = round(hv - bv, 2) if (bv is not None and hv is not None) else None
    return {
        "ok": base["frames"] > 0 and head["frames"] > 0,
        "window": {"from_s": from_s, "to_s": to_s},
        "base": base,
        "head": head,
        "delta": delta,
    }


def format_compare_markdown(comp: dict[str, Any], *, base_label: str = "Base", head_label: str = "Head") -> str:
    """Render a `larpcity/larp` PR-ready Markdown Before/After table."""
    b, h, d = comp["base"], comp["head"], comp["delta"]
    rows = [
        ("FPS mean", "fps_mean", ""),
        ("1% low FPS", "fps_1pct_low", ""),
        ("0.1% low FPS", "fps_0_1pct_low", ""),
        ("FrameTime p50", "ft_p50_ms", " ms"),
        ("FrameTime p99", "ft_p99_ms", " ms"),
        ("FrameTime p999", "ft_p999_ms", " ms"),
        ("FrameTime max", "ft_max_ms", " ms"),
        ("Stalls >150ms/min", "stalls_150_per_min", ""),
        ("Stalls >250ms/min", "stalls_250_per_min", ""),
    ]
    lines = [
        f"| Metric | {base_label} | {head_label} | Delta |",
        "|---|---:|---:|---:|",
    ]
    for title, key, unit in rows:
        bv = f"{b[key]}{unit}" if b.get(key) is not None else "n/a"
        hv = f"{h[key]}{unit}" if h.get(key) is not None else "n/a"
        dv = f"{d[key]:+.2f}{unit}" if d.get(key) is not None else "n/a"
        lines.append(f"| {title} | {bv} | {hv} | {dv} |")
    return "\n".join(lines) + "\n"
