"""Standalone PresentMon 2.x CSV frame-pacing & before/after PR comparator.

Computes windowed FPS mean, 1% / 0.1% lows, FrameTime p50 / p90 / p99 / p999 / max,
hitch stalls (>150 ms and >250 ms per minute), and CPU-busy vs GPU-busy split.
"""

from __future__ import annotations

import csv
from datetime import datetime
import json
import math
import statistics as st
from pathlib import Path
from typing import Any

from larp_qa import log_metrics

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


_DELTA_KEYS = (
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
    "cpu_busy_med_ms",
    "gpu_busy_med_ms",
)


def _compute_delta(base: dict[str, Any], head: dict[str, Any]) -> dict[str, float | None]:
    delta: dict[str, float | None] = {}
    for k in _DELTA_KEYS:
        bv, hv = base.get(k), head.get(k)
        delta[k] = round(float(hv) - float(bv), 2) if (bv is not None and hv is not None) else None
    return delta


def discover_scene_csvs(run_dir: str | Path) -> dict[str, Path]:
    """Discover per-scene PresentMon CSVs in deterministic order (`batch_4scene_summary.json` or glob)."""
    rdir = Path(run_dir)
    if not rdir.is_dir():
        return {}
    found: dict[str, Path] = {}
    sum_file = rdir / "batch_4scene_summary.json"
    if sum_file.is_file():
        try:
            data = json.loads(sum_file.read_text(encoding="utf-8"))
            for sc in data.get("scenes", []):
                sname = str(sc.get("scene") or "").strip()
                csv_name = str(sc.get("presentmon_csv") or "").strip()
                if sname and csv_name:
                    p = (rdir / csv_name).resolve()
                    if p.is_file() and p.is_relative_to(rdir.resolve()):
                        found[sname] = p
        except (OSError, json.JSONDecodeError):
            pass
    for p in sorted(rdir.glob("*_presentmon.csv")):
        if not p.is_file():
            continue
        sname = p.name[: -len("_presentmon.csv")]
        if sname and sname not in found:
            found[sname] = p
    return found


def summarize_run(
    run_or_csv: str | Path,
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
) -> dict[str, Any]:
    """Summarize a single PresentMon CSV or a multi-scene batch run directory."""
    p = Path(run_or_csv)
    if p.is_dir():
        scene_csvs = discover_scene_csvs(p)
        if scene_csvs:
            scenes: dict[str, dict[str, Any]] = {}
            pooled_rows: list[dict[str, float | None]] = []
            for sname, csv_p in scene_csvs.items():
                rows = load_presentmon_csv(csv_p)
                scenes[sname] = summarize_rows(rows, from_s=from_s, to_s=to_s)
                for r in rows:
                    s_val = float(r.get("s") or 0.0)
                    if s_val >= from_s and (to_s is None or s_val <= to_s):
                        pooled_rows.append({**r, "s": 0.0})
            overall = summarize_rows(pooled_rows, from_s=0.0, to_s=None)
            overall["scene_count"] = len(scenes)
            overall["scenes"] = scenes
            return overall
    summary = summarize_rows(load_presentmon_csv(p), from_s=from_s, to_s=to_s)
    summary["scene_count"] = 0
    summary["scenes"] = {}
    return summary


def _infer_run_timestamp(path: Path) -> float | None:
    """Infer a run timestamp (POSIX seconds) from summary/seal JSON or newest CSV/log mtime."""
    if path.is_file():
        try:
            return path.stat().st_mtime
        except OSError:
            return None
    if not path.is_dir():
        return None
    for meta_name in ("batch_4scene_summary.json", "larp-seal.json", "seal.json"):
        mp = path / meta_name
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                data = None
            if isinstance(data, dict):
                raw_ts = data.get("timestamp_utc") or data.get("created_utc")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        return datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
    mtimes: list[float] = []
    for pat in ("presentmon.csv", "play.log", "*/presentmon.csv", "logs/play.log"):
        for fp in path.glob(pat):
            try:
                mtimes.append(fp.stat().st_mtime)
            except OSError:
                pass
    return max(mtimes) if mtimes else None


def compare_runs(
    base_path: str | Path,
    head_path: str | Path,
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
    stale_control_hours: float = 2.0,
) -> dict[str, Any]:
    """Compare before (`base_path`) vs after (`head_path`) PresentMon CSVs/batches and `play.log` metrics."""
    bp, hp = Path(base_path), Path(head_path)
    base = summarize_run(bp, from_s=from_s, to_s=to_s)
    head = summarize_run(hp, from_s=from_s, to_s=to_s)
    delta = _compute_delta(base, head)

    b_scenes = base.get("scenes") or {}
    h_scenes = head.get("scenes") or {}
    scene_comps: dict[str, dict[str, Any]] = {}
    for sname, b_sc in b_scenes.items():
        if sname in h_scenes:
            h_sc = h_scenes[sname]
            scene_comps[sname] = {"base": b_sc, "head": h_sc, "delta": _compute_delta(b_sc, h_sc)}

    b_log = log_metrics.parse_play_log(bp) if bp.is_dir() else {"present": False}
    h_log = log_metrics.parse_play_log(hp) if hp.is_dir() else {"present": False}
    play_log_cmp = log_metrics.compare_play_logs(
        b_log,
        h_log,
        base_cpu_busy_ms=base.get("cpu_busy_med_ms"),
        head_cpu_busy_ms=head.get("cpu_busy_med_ms"),
        base_gpu_busy_ms=base.get("gpu_busy_med_ms"),
        head_gpu_busy_ms=head.get("gpu_busy_med_ms"),
    )

    warnings: list[dict[str, Any]] = []
    b_ts = _infer_run_timestamp(bp)
    h_ts = _infer_run_timestamp(hp)
    age_hours: float | None = None
    if b_ts is not None and h_ts is not None:
        age_hours = round(abs(h_ts - b_ts) / 3600.0, 2)
        if stale_control_hours and stale_control_hours > 0 and age_hours > stale_control_hours:
            warnings.append({
                "code": "CONTROL_STALE",
                "severity": "warn",
                "age_hours": age_hours,
                "threshold_hours": stale_control_hours,
                "detail": (
                    f"Control run age differs from candidate by {age_hours:.2f}h "
                    f"(>{stale_control_hours:.1f}h threshold); consider an interleaved A/B re-run."
                ),
            })

    for side_label, pm_sum, pl_sum in (("base", base, b_log), ("head", head, h_log)):
        if not pm_sum.get("frames") or not (isinstance(pl_sum, dict) and pl_sum.get("present")):
            continue
        f3d = pl_sum.get("frame_3d") or {}
        steady_n = int((pl_sum.get("samples") or {}).get("steady_3d_frames") or 0)
        pl_fps = f3d.get("fps_med")
        pl_ms = f3d.get("ms_med")
        if steady_n <= 0 or pl_fps is None or pl_ms is None or float(pl_fps) < 10.0 or float(pl_ms) >= 120.0:
            continue
        ft_max = float(pm_sum.get("ft_max_ms") or 0.0)
        st150 = int(pm_sum.get("stalls_150ms") or 0)
        ft_p50 = float(pm_sum.get("ft_p50_ms") or 0.0)
        pm_fps = float(pm_sum.get("fps_mean") or 0.0)
        if ft_max >= 900.0 or (st150 >= 3 and (ft_p50 >= 150.0 or pm_fps < float(pl_fps) * 0.6)):
            warnings.append({
                "code": "DWM_ETW_SLEEP_GAPS",
                "severity": "warn",
                "side": side_label,
                "detail": (
                    f"{side_label} PresentMon shows ETW coalescing/sleep gaps "
                    f"(ft_max={ft_max:.1f}ms, stalls_150={st150}, pm_fps={pm_fps:.2f}) "
                    f"while play.log steady-3D holds {float(pl_fps):.2f} fps ({float(pl_ms):.2f}ms)."
                ),
            })

    return {
        "ok": base["frames"] > 0 and head["frames"] > 0,
        "window": {"from_s": from_s, "to_s": to_s},
        "base": base,
        "head": head,
        "delta": delta,
        "scenes": scene_comps,
        "play_log": play_log_cmp,
        "control_age_hours": age_hours,
        "warnings": warnings,
    }


def _fmt_val(v: float | int | None, unit: str = "") -> str:
    return f"{v}{unit}" if v is not None else "n/a"


def _fmt_delta(v: float | int | None, unit: str = "", digits: int = 2) -> str:
    if v is None:
        return "n/a"
    return f"{float(v):+.{digits}f}{unit}" if digits > 0 else f"{int(round(float(v))):+d}{unit}"


def format_compare_markdown(comp: dict[str, Any], *, base_label: str = "Base", head_label: str = "Head") -> str:
    """Render a `larpcity/larp` PR-ready Markdown Before/After table (with scenes & `play.log` deltas)."""
    b, h, d = comp["base"], comp["head"], comp["delta"]
    rows = [
        ("FPS mean", "fps_mean", ""),
        ("1% low FPS", "fps_1pct_low", ""),
        ("0.1% low FPS", "fps_0_1pct_low", ""),
        ("FrameTime p50", "ft_p50_ms", " ms"),
        ("FrameTime p99", "ft_p99_ms", " ms"),
        ("FrameTime p999", "ft_p999_ms", " ms"),
        ("FrameTime max", "ft_max_ms", " ms"),
        ("CPUBusy med", "cpu_busy_med_ms", " ms"),
        ("GPUBusy med", "gpu_busy_med_ms", " ms"),
        ("Stalls >150ms/min", "stalls_150_per_min", ""),
        ("Stalls >250ms/min", "stalls_250_per_min", ""),
    ]
    lines = [
        f"| Metric | {base_label} | {head_label} | Delta |",
        "|---|---:|---:|---:|",
    ]
    for title, key, unit in rows:
        lines.append(f"| {title} | {_fmt_val(b.get(key), unit)} | {_fmt_val(h.get(key), unit)} | {_fmt_delta(d.get(key), unit)} |")

    pl = comp.get("play_log") or {}
    if pl.get("base_present") or pl.get("head_present"):
        dec = pl.get("decomposition") or {}
        bf, hf = (pl.get("base") or {}).get("frame_3d", {}), (pl.get("head") or {}).get("frame_3d", {})
        bm, hm = (pl.get("base") or {}).get("memory", {}), (pl.get("head") or {}).get("memory", {})
        bp, hp = (pl.get("base") or {}).get("pipelines", {}), (pl.get("head") or {}).get("pipelines", {})
        pd = pl.get("delta") or {}
        lines.extend([
            "",
            f"| Subsystem / Memory (`play.log`) | {base_label} | {head_label} | Delta |",
            "|---|---:|---:|---:|",
            f"| `prep_3d_med` (`preparing`) | {_fmt_val(bf.get('prep_3d_med_ms'), ' ms')} | {_fmt_val(hf.get('prep_3d_med_ms'), ' ms')} | {_fmt_delta(pd.get('prep_3d_med_ms'), ' ms')} |",
            f"| `non_prep_cpu` (`CPUBusy - prep`) | {_fmt_val(dec.get('base_non_prep_cpu_ms'), ' ms')} | {_fmt_val(dec.get('head_non_prep_cpu_ms'), ' ms')} | {_fmt_delta(dec.get('delta_non_prep_cpu_ms'), ' ms')} |",
            f"| `gpu_wait_3d_med` | {_fmt_val(bf.get('gpu_wait_3d_med_ms'), ' ms')} | {_fmt_val(hf.get('gpu_wait_3d_med_ms'), ' ms')} | {_fmt_delta(pd.get('gpu_wait_3d_med_ms'), ' ms')} |",
            f"| Shared GPU MB (`3D med`) | {_fmt_val(bm.get('shared_3d_med_mb'), ' MB')} | {_fmt_val(hm.get('shared_3d_med_mb'), ' MB')} | {_fmt_delta(pd.get('shared_3d_med_mb'), ' MB', 1)} |",
            f"| Shared GPU MB (`max`) | {_fmt_val(bm.get('shared_max_mb'), ' MB')} | {_fmt_val(hm.get('shared_max_mb'), ' MB')} | {_fmt_delta(pd.get('shared_max_mb'), ' MB', 1)} |",
            f"| Card VRAM MB (`max`) | {_fmt_val(bm.get('card_max_mb'), ' MB')} | {_fmt_val(hm.get('card_max_mb'), ' MB')} | {_fmt_delta(pd.get('card_max_mb'), ' MB', 1)} |",
            f"| Process Private RAM (`max`) | {_fmt_val(bm.get('process_max_mb'), ' MB')} | {_fmt_val(hm.get('process_max_mb'), ' MB')} | {_fmt_delta(pd.get('process_max_mb'), ' MB', 1)} |",
            f"| Objects Waiting (`max`) | {_fmt_val(bm.get('objects_waiting_max'))} | {_fmt_val(hm.get('objects_waiting_max'))} | {_fmt_delta(pd.get('objects_waiting_max'), '', 0)} |",
            f"| `created_without_blob` | {_fmt_val(bp.get('created_without_blob'))} | {_fmt_val(hp.get('created_without_blob'))} | {_fmt_delta(pd.get('created_without_blob'), '', 0)} |",
            f"| `shader_cache_misses` | {_fmt_val(bp.get('shader_cache_misses'))} | {_fmt_val(hp.get('shader_cache_misses'))} | {_fmt_delta(pd.get('shader_cache_misses'), '', 0)} |",
        ])
        if pl.get("flags"):
            lines.append("")
            lines.append("**Auto-Flagged Alerts:** " + "; ".join(f"`{f['code']}` ({f['detail']})" for f in pl["flags"]))

    if comp.get("warnings"):
        lines.append("")
        lines.append("**Warnings:** " + "; ".join(f"`{w['code']}` ({w['detail']})" for w in comp["warnings"]))

    scenes = comp.get("scenes") or {}
    if scenes:
        lines.extend([
            "",
            "| Scene | FPS Base -> Head | p99 Base -> Head | CPUBusy Base -> Head | GPUBusy Base -> Head |",
            "|---|---:|---:|---:|---:|",
        ])
        for sname, sc in scenes.items():
            sb, sh, sd = sc["base"], sc["head"], sc["delta"]
            lines.append(
                f"| {sname} | {sb.get('fps_mean')} -> {sh.get('fps_mean')} ({_fmt_delta(sd.get('fps_mean'))}) | "
                f"{sb.get('ft_p99_ms')} -> {sh.get('ft_p99_ms')} ms | "
                f"{sb.get('cpu_busy_med_ms')} -> {sh.get('cpu_busy_med_ms')} ms | "
                f"{sb.get('gpu_busy_med_ms')} -> {sh.get('gpu_busy_med_ms')} ms |"
            )

    return "\n".join(lines) + "\n"
