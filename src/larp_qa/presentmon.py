"""Standalone PresentMon 2.x & Linux MangoHud CSV frame-pacing & before/after PR comparator.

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

_PRESENTMON_TIME_COLS = frozenset({
    "CPUStartTimeInSeconds",
    "TimeInSeconds",
    "CPUStartTimeInMs",
    "TimeInMs",
    "CPUStartTime",
})
_MANGOHUD_META_REQUIRED = frozenset({"os", "cpu", "gpu", "ram"})
_MANGOHUD_HINT_COLS = frozenset({
    "frametime",
    "cpu_load",
    "cpu_usage",
    "gpu_load",
    "gpu_usage",
    "cpu_temp",
    "gpu_temp",
    "gpu_core_clock",
    "gpu_mem_clock",
    "gpu_vram_used",
    "gpu_vram",
    "vram_used",
    "vram",
    "gpu_power",
    "ram_used",
    "ram",
    "swap_used",
    "process_rss",
    "elapsed",
})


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


def _next_nonempty_row(reader: Any) -> list[str] | None:
    for row in reader:
        if row and any(c.strip() for c in row):
            return row
    return None


def _is_mangohud_meta_header(row: list[str]) -> bool:
    norm = [c.strip().lower() for c in row if c.strip()]
    norm_set = set(norm)
    return (
        len(norm) >= 4
        and _MANGOHUD_META_REQUIRED.issubset(norm_set)
        and "frametime" not in norm_set
        and "fps" not in norm_set
    )


def _is_mangohud_data_header(headers: list[str]) -> bool:
    stripped = [c.strip() for c in headers if c.strip()]
    col_set = set(stripped)
    if col_set & _PRESENTMON_TIME_COLS:
        return False
    if col_set & {"MsBetweenPresents", "msBetweenPresents"}:
        return False
    lower_set = {c.lower() for c in stripped}
    if "frametime" in col_set:
        return True
    if "frametime" in lower_set and "FrameTime" not in col_set:
        return True
    return "fps" in lower_set and bool(lower_set & _MANGOHUD_HINT_COLS)


def _read_csv_preamble(reader: Any) -> tuple[bool, dict[str, str], list[str]]:
    """Inspect CSV preamble for MangoHud metadata block + telemetry column headers.

    Returns `(is_mangohud, metadata, headers)`.
    """
    first = _next_nonempty_row(reader)
    if first is None:
        return False, {}, []

    # MangoHud `log_versioning` may prepend a single version tag line (e.g. `v1`).
    if len(first) == 1 and first[0].strip().lower().startswith("v") and first[0].strip()[1:].isdigit():
        nxt = _next_nonempty_row(reader)
        if nxt is None:
            return False, {}, []
        first = nxt

    if _is_mangohud_meta_header(first):
        meta_keys = [c.strip().lower() for c in first]
        meta_vals = _next_nonempty_row(reader)
        if meta_vals is None:
            return True, {}, []
        meta = {
            meta_keys[i]: meta_vals[i].strip()
            for i in range(min(len(meta_keys), len(meta_vals)))
            if meta_keys[i]
        }
        hdr_row = _next_nonempty_row(reader)
        if hdr_row is None:
            return True, meta, []
        return True, meta, [c.strip() for c in hdr_row]

    headers = [c.strip() for c in first]
    return _is_mangohud_data_header(headers), {}, headers


def is_mangohud_csv(csv_path: str | Path) -> bool:
    """Return True if `csv_path` has MangoHud metadata or telemetry headers."""
    p = Path(csv_path)
    if not p.is_file():
        return False
    try:
        with p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            is_mh, _, headers = _read_csv_preamble(csv.reader(fh))
            return is_mh and bool(headers)
    except OSError:
        return False


def parse_mangohud_metadata(csv_path: str | Path) -> dict[str, str]:
    """Extract MangoHud 2-line header metadata (`os`, `cpu`, `gpu`, ...) if present."""
    p = Path(csv_path)
    if not p.is_file():
        return {}
    try:
        with p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            is_mh, meta, _ = _read_csv_preamble(csv.reader(fh))
            return meta if is_mh else {}
    except OSError:
        return {}


def find_presentmon_csv(run_or_csv: str | Path) -> Path:
    """Resolve a PresentMon or MangoHud CSV path or a run directory containing one."""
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
        mh_direct = p / "mangohud.csv"
        if mh_direct.is_file():
            return mh_direct
        mh_csvs = sorted(
            c for c in p.glob("*mangohud*.csv")
            if c.is_file() and not c.name.lower().endswith("_summary.csv")
        )
        if mh_csvs:
            return mh_csvs[0]
        for cand in sorted(p.glob("*.csv")):
            if cand.is_file() and not cand.name.lower().endswith("_summary.csv") and is_mangohud_csv(cand):
                return cand
    raise FileNotFoundError(f"no PresentMon or MangoHud CSV found for {p}")


def _pick_col(col_idx: dict[str, int], *names: str) -> int | None:
    for name in names:
        if name in col_idx:
            return col_idx[name]
    return None


def _load_mangohud_rows(
    reader: Any,
    headers: list[str],
    *,
    collect_extras: bool = False,
) -> tuple[list[dict[str, float | None]], list[dict[str, float | None]]]:
    """Parse MangoHud telemetry rows into normalized `{t, ft, cpu, gpu}` records and optional aux samples."""
    col_idx: dict[str, int] = {}
    for idx, name in enumerate(headers):
        key = name.lower()
        if key and key not in col_idx:
            col_idx[key] = idx

    ft_key = "frametime" if "frametime" in col_idx else ("frame_time" if "frame_time" in col_idx else None)
    has_fps = "fps" in col_idx
    if ft_key is None and not has_fps:
        return [], []
    elapsed_idx = col_idx.get("elapsed")
    aux_cols = {
        "cpu_load": _pick_col(col_idx, "cpu_load", "cpu_usage"),
        "gpu_load": _pick_col(col_idx, "gpu_load", "gpu_usage"),
        "vram_raw": _pick_col(col_idx, "gpu_vram_used", "vram_used", "vram", "gpu_vram"),
        "ram_raw": _pick_col(col_idx, "ram_used", "ram"),
        "gpu_temp": _pick_col(col_idx, "gpu_temp"),
        "gpu_power": _pick_col(col_idx, "gpu_power"),
    }

    samples: list[tuple[float, float | None, dict[str, float | None]]] = []
    for raw_row in reader:
        if not raw_row or not any(c.strip() for c in raw_row):
            continue
        if ft_key is not None:
            i_ft = col_idx[ft_key]
            ft = _float_or_none(raw_row[i_ft].strip() if i_ft < len(raw_row) else None)
        else:
            i_fps = col_idx["fps"]
            fps_val = _float_or_none(raw_row[i_fps].strip() if i_fps < len(raw_row) else None)
            ft = (1000.0 / fps_val) if (fps_val is not None and fps_val > 0.0) else None
        if ft is None or ft <= 0.0:
            continue

        elapsed_val: float | None = None
        if elapsed_idx is not None and elapsed_idx < len(raw_row):
            elapsed_val = _float_or_none(raw_row[elapsed_idx].strip())
        aux: dict[str, float | None] = {}
        if collect_extras:
            for ak, aidx in aux_cols.items():
                if aidx is not None and aidx < len(raw_row):
                    aux[ak] = _float_or_none(raw_row[aidx].strip())
                else:
                    aux[ak] = None
        samples.append((ft, elapsed_val, aux))

    if not samples:
        return [], []

    use_elapsed = (
        elapsed_idx is not None
        and len(samples) >= 2
        and all(e is not None for _, e, _ in samples)
    )
    if use_elapsed:
        es = [float(e) for _, e, _ in samples if e is not None]
        if all(b >= a for a, b in zip(es, es[1:])) and es[-1] > es[0]:
            de = es[-1] - es[0]
            dft_s = sum(ft for ft, _, _ in samples[:-1]) / 1000.0
            if dft_s > 0.0:
                ratio = de / dft_s
                if ratio >= 1e8:
                    e_div = 1_000_000_000.0
                elif ratio >= 1e5:
                    e_div = 1_000_000.0
                elif ratio >= 100.0:
                    e_div = 1_000.0
                else:
                    e_div = 1.0
            else:
                e_div = 1_000_000_000.0 if es[-1] > 1e8 else (1_000_000.0 if es[-1] > 1e5 else 1.0)
            base_rows = [{"t": e / e_div, "ft": ft, "cpu": None, "gpu": None} for (ft, _, _), e in zip(samples, es)]
            return base_rows, [aux for _, _, aux in samples]

    rows: list[dict[str, float | None]] = []
    cum_s = 0.0
    for ft, _, _ in samples:
        rows.append({"t": cum_s, "ft": ft, "cpu": None, "gpu": None})
        cum_s += ft / 1000.0
    return rows, [aux for _, _, aux in samples]


def _normalize_mh_mem_mb(vals: list[float], *, gib_cutoff: float = 128.0) -> list[float]:
    if not vals:
        return []
    hi = max(vals)
    if hi <= 0.0:
        return [0.0 for _ in vals]
    if hi >= 1_048_576.0:
        return [v / 1_048_576.0 for v in vals]
    if hi <= gib_cutoff:
        return [v * 1024.0 for v in vals]
    return vals


def _summarize_mangohud_extras(
    rows: list[dict[str, float | None]],
    extras: list[dict[str, float | None]],
    meta: dict[str, str],
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
) -> dict[str, Any]:
    win_ext = [
        ext
        for r, ext in zip(rows, extras)
        if float(r.get("s") or 0.0) >= from_s and (to_s is None or float(r.get("s") or 0.0) <= to_s)
    ]
    cpu_loads = [float(x["cpu_load"]) for x in win_ext if x.get("cpu_load") is not None]
    gpu_loads = [float(x["gpu_load"]) for x in win_ext if x.get("gpu_load") is not None]
    vram_raw = [float(x["vram_raw"]) for x in win_ext if x.get("vram_raw") is not None]
    ram_raw = [float(x["ram_raw"]) for x in win_ext if x.get("ram_raw") is not None]
    gpu_temps = [float(x["gpu_temp"]) for x in win_ext if x.get("gpu_temp") is not None]
    gpu_powers = [float(x["gpu_power"]) for x in win_ext if x.get("gpu_power") is not None]
    vram_mb = _normalize_mh_mem_mb(vram_raw, gib_cutoff=128.0)
    ram_mb = _normalize_mh_mem_mb(ram_raw, gib_cutoff=256.0)
    return {
        "gpu_load_med_pct": round(st.median(gpu_loads), 1) if gpu_loads else None,
        "cpu_load_med_pct": round(st.median(cpu_loads), 1) if cpu_loads else None,
        "vram_used_mb_med": round(st.median(vram_mb), 1) if vram_mb else None,
        "vram_used_mb_max": round(max(vram_mb), 1) if vram_mb else None,
        "ram_used_mb_med": round(st.median(ram_mb), 1) if ram_mb else None,
        "ram_used_mb_max": round(max(ram_mb), 1) if ram_mb else None,
        "gpu_temp_med_c": round(st.median(gpu_temps), 1) if gpu_temps else None,
        "gpu_power_med_w": round(st.median(gpu_powers), 1) if gpu_powers else None,
        "system_info": dict(meta),
    }


def _load_csv_bundle(
    path: str | Path,
    *,
    collect_extras: bool = False,
) -> tuple[str, dict[str, str], list[dict[str, float | None]], list[dict[str, float | None]]]:
    csv_path = find_presentmon_csv(path)
    rows: list[dict[str, float | None]] = []
    extras: list[dict[str, float | None]] = []
    source = "presentmon"
    meta: dict[str, str] = {}
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        is_mh, meta, headers = _read_csv_preamble(reader)
        if not headers:
            return ("mangohud" if is_mh else "presentmon"), meta, [], []
        if is_mh:
            source = "mangohud"
            rows, extras = _load_mangohud_rows(reader, headers, collect_extras=collect_extras)
        else:
            cols = set(headers)
            if cols & {"CPUStartTimeInSeconds", "TimeInSeconds"}:
                t_scale = 1.0
            elif cols & {"CPUStartTimeInMs", "TimeInMs", "CPUStartTime"}:
                t_scale = 0.001
            else:
                t_scale = 1.0

            for raw_row in reader:
                if not raw_row or not any(c.strip() for c in raw_row):
                    continue
                raw = {
                    headers[i]: raw_row[i].strip()
                    for i in range(min(len(headers), len(raw_row)))
                    if headers[i]
                }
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
    return source, meta, rows, extras


def load_presentmon_csv(path: str | Path) -> list[dict[str, float | None]]:
    """Parse a PresentMon 1.x / 2.x or MangoHud CSV into rows with `s` (sec), `ft`, `cpu`, `gpu` (ms)."""
    _, _, rows, _ = _load_csv_bundle(path, collect_extras=False)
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
                csv_name = str(sc.get("presentmon_csv") or sc.get("mangohud_csv") or sc.get("frame_csv") or "").strip()
                if sname and csv_name:
                    p = (rdir / csv_name).resolve()
                    if p.is_file() and p.is_relative_to(rdir.resolve()):
                        found[sname] = p
        except (OSError, json.JSONDecodeError):
            pass
    for suffix in ("_presentmon.csv", "_mangohud.csv"):
        for p in sorted(rdir.glob(f"*{suffix}")):
            if not p.is_file():
                continue
            sname = p.name[: -len(suffix)]
            if sname and sname not in found:
                found[sname] = p
    return found


_MH_DELTA_KEYS = (
    "gpu_load_med_pct",
    "cpu_load_med_pct",
    "vram_used_mb_med",
    "vram_used_mb_max",
    "ram_used_mb_med",
    "ram_used_mb_max",
    "gpu_temp_med_c",
    "gpu_power_med_w",
)


def _empty_phases() -> dict[str, Any]:
    return {
        "detected": False,
        "method": "none",
        "split_s": None,
        "pre_3d": None,
        "steady_3d": None,
        "fps_ratio": None,
    }


def detect_phase_split(
    rows: list[dict[str, float | None]],
    *,
    play_log_split_s: float | None = None,
) -> dict[str, Any]:
    """Detect a pre-3D/menu high-FPS phase followed by a sustained heavy-3D phase."""
    out = _empty_phases()
    if len(rows) < 20:
        return out
    s_start = float(rows[0].get("s") or 0.0)
    s_end = float(rows[-1].get("s") or 0.0)
    if (s_end - s_start) < 5.0:
        return out

    if play_log_split_s is not None and play_log_split_s >= 1.0 and s_start < play_log_split_s < s_end:
        split_val = round(float(play_log_split_s), 2)
        pre_sum = summarize_rows(rows, from_s=0.0, to_s=max(0.0, float(play_log_split_s) - 1e-4))
        post_sum = summarize_rows(rows, from_s=float(play_log_split_s), to_s=None)
        if pre_sum["frames"] >= 5 and post_sum["frames"] >= 5:
            fps_ratio = round(float(pre_sum["fps_mean"] or 0.0) / max(float(post_sum["fps_mean"] or 0.0), 0.01), 2)
            ft_ratio = float(post_sum["ft_p50_ms"] or 0.0) / max(float(pre_sum["ft_p50_ms"] or 0.0), 0.01)
            return {
                "detected": bool(fps_ratio >= 1.5 or ft_ratio >= 1.5),
                "method": "play_log",
                "split_s": split_val,
                "pre_3d": pre_sum,
                "steady_3d": post_sum,
                "fps_ratio": fps_ratio,
            }

    bucket_map: dict[int, tuple[float, list[float]]] = {}
    for r in rows:
        ft = r.get("ft")
        if ft is None or ft <= 0.0:
            continue
        s_val = float(r.get("s") or 0.0)
        b_key = int(s_val)
        if b_key not in bucket_map:
            bucket_map[b_key] = (s_val, [float(ft)])
        else:
            bucket_map[b_key][1].append(float(ft))

    buckets = [(first_s, float(st.median(fts))) for _, (first_s, fts) in sorted(bucket_map.items())]
    if len(buckets) < 6:
        return out

    for k in range(3, len(buckets) - 2):
        pre_med = float(st.median(b[1] for b in buckets[:k]))
        win_med = float(st.median(b[1] for b in buckets[k : k + 3]))
        post_med = float(st.median(b[1] for b in buckets[k:]))
        if (
            pre_med > 0.0
            and buckets[k][1] >= 2.0 * pre_med
            and win_med >= 2.5 * pre_med
            and post_med >= 2.0 * pre_med
            and post_med >= 25.0
        ):
            raw_split = float(buckets[k][0])
            pre_sum = summarize_rows(rows, from_s=0.0, to_s=max(0.0, raw_split - 1e-4))
            post_sum = summarize_rows(rows, from_s=raw_split, to_s=None)
            if pre_sum["frames"] >= 5 and post_sum["frames"] >= 5:
                fps_ratio = round(float(pre_sum["fps_mean"] or 0.0) / max(float(post_sum["fps_mean"] or 0.0), 0.01), 2)
                return {
                    "detected": True,
                    "method": "frametime_transition",
                    "split_s": round(raw_split, 2),
                    "pre_3d": pre_sum,
                    "steady_3d": post_sum,
                    "fps_ratio": fps_ratio,
                }
            break
    return out


def summarize_run(
    run_or_csv: str | Path,
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
    auto_3d: bool = False,
) -> dict[str, Any]:
    """Summarize a single PresentMon / MangoHud CSV or multi-scene batch run directory."""
    p = Path(run_or_csv)
    if p.is_dir():
        scene_csvs = discover_scene_csvs(p)
        if scene_csvs:
            scenes: dict[str, dict[str, Any]] = {}
            pooled_rows: list[dict[str, float | None]] = []
            pooled_extras: list[dict[str, float | None]] = []
            sources: set[str] = set()
            first_meta: dict[str, str] = {}
            for sname, csv_p in scene_csvs.items():
                src, meta, rows, extras = _load_csv_bundle(csv_p, collect_extras=True)
                sources.add(src)
                if not first_meta and meta:
                    first_meta = meta
                sc_sum = summarize_rows(rows, from_s=from_s, to_s=to_s)
                sc_sum["telemetry_source"] = src
                if src == "mangohud":
                    sc_sum["mangohud"] = _summarize_mangohud_extras(rows, extras, meta, from_s=from_s, to_s=to_s)
                scenes[sname] = sc_sum
                for idx_r, r in enumerate(rows):
                    s_val = float(r.get("s") or 0.0)
                    if s_val >= from_s and (to_s is None or s_val <= to_s):
                        pooled_rows.append({**r, "s": 0.0})
                        if src == "mangohud" and idx_r < len(extras):
                            pooled_extras.append(extras[idx_r])
            overall = summarize_rows(pooled_rows, from_s=0.0, to_s=None)
            overall_src = "mangohud" if sources == {"mangohud"} else ("mixed" if len(sources) > 1 else (next(iter(sources)) if sources else "presentmon"))
            overall["telemetry_source"] = overall_src
            if pooled_extras and "mangohud" in sources:
                overall["mangohud"] = _summarize_mangohud_extras(pooled_rows, pooled_extras, first_meta, from_s=0.0, to_s=None)
            overall["window"] = {"from_s": from_s, "to_s": to_s, "auto_3d": bool(auto_3d), "auto_3d_applied": False}
            overall["phases"] = _empty_phases()
            overall["scene_count"] = len(scenes)
            overall["scenes"] = scenes
            return overall
    src, meta, rows, extras = _load_csv_bundle(p, collect_extras=True)
    play_log_split_s: float | None = None
    if p.is_dir() and log_metrics.find_play_log(p) is not None:
        pl = log_metrics.parse_play_log(p)
        raw_split = (pl.get("samples") or {}).get("steady_3d_start_s")
        if raw_split is not None:
            play_log_split_s = float(raw_split)

    phase_info = detect_phase_split(rows, play_log_split_s=play_log_split_s)
    eff_from_s = float(from_s)
    auto_3d_applied = False
    if (
        auto_3d
        and eff_from_s == 0.0
        and to_s is None
        and phase_info["split_s"] is not None
        and (phase_info["detected"] or phase_info["method"] == "play_log")
    ):
        eff_from_s = float(phase_info["split_s"])
        auto_3d_applied = True

    summary = summarize_rows(rows, from_s=eff_from_s, to_s=to_s)
    summary["telemetry_source"] = src
    if src == "mangohud":
        summary["mangohud"] = _summarize_mangohud_extras(rows, extras, meta, from_s=eff_from_s, to_s=to_s)
    summary["window"] = {
        "from_s": eff_from_s,
        "to_s": to_s,
        "auto_3d": bool(auto_3d),
        "auto_3d_applied": auto_3d_applied,
    }
    summary["phases"] = phase_info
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
    for pat in (
        "presentmon.csv",
        "mangohud.csv",
        "*mangohud*.csv",
        "*.csv",
        "play.log",
        "session.log",
        "minixs-play-*.log",
        "*/presentmon.csv",
        "logs/play.log",
        "logs/session.log",
        "logs/minixs-play-*.log",
    ):
        for fp in path.glob(pat):
            try:
                mtimes.append(fp.stat().st_mtime)
            except OSError:
                pass
    return max(mtimes) if mtimes else None


def _compare_mangohud(base: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    bm = base.get("mangohud") or {}
    hm = head.get("mangohud") or {}
    b_present = "mangohud" in base
    h_present = "mangohud" in head
    delta: dict[str, float | None] = {}
    for k in _MH_DELTA_KEYS:
        bv, hv = bm.get(k), hm.get(k)
        delta[k] = round(float(hv) - float(bv), 1) if (bv is not None and hv is not None) else None
    return {
        "base_present": b_present,
        "head_present": h_present,
        "base": bm,
        "head": hm,
        "delta": delta,
    }


def compare_runs(
    base_path: str | Path,
    head_path: str | Path,
    *,
    from_s: float = 0.0,
    to_s: float | None = None,
    auto_3d: bool = False,
    stale_control_hours: float = 2.0,
) -> dict[str, Any]:
    """Compare before (`base_path`) vs after (`head_path`) PresentMon/MangoHud CSVs/batches and `play.log` metrics."""
    bp, hp = Path(base_path), Path(head_path)
    base = summarize_run(bp, from_s=from_s, to_s=to_s, auto_3d=auto_3d)
    head = summarize_run(hp, from_s=from_s, to_s=to_s, auto_3d=auto_3d)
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

    if not auto_3d and from_s == 0.0 and to_s is None:
        for side_label, pm_sum in (("base", base), ("head", head)):
            ph = pm_sum.get("phases") or {}
            if ph.get("detected"):
                pre = ph.get("pre_3d") or {}
                st3 = ph.get("steady_3d") or {}
                warnings.append({
                    "code": "PHASE_BLEND_DETECTED",
                    "severity": "warn",
                    "side": side_label,
                    "split_s": ph.get("split_s"),
                    "method": ph.get("method"),
                    "detail": (
                        f"{side_label} blends pre-3D ({pre.get('fps_mean')} fps) and "
                        f"steady-3D ({st3.get('fps_mean')} fps) across split_s={ph.get('split_s')}s "
                        f"({ph.get('method')}); re-run with --from-s {ph.get('split_s')} or --auto-3d."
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

    b_win = base.get("window") or {}
    h_win = head.get("window") or {}
    return {
        "ok": base["frames"] > 0 and head["frames"] > 0,
        "window": {
            "from_s": from_s,
            "to_s": to_s,
            "auto_3d": bool(auto_3d),
            "base_from_s": b_win.get("from_s", from_s),
            "head_from_s": h_win.get("from_s", from_s),
            "auto_3d_applied": bool(b_win.get("auto_3d_applied") or h_win.get("auto_3d_applied")),
        },
        "base": base,
        "head": head,
        "delta": delta,
        "mangohud": _compare_mangohud(base, head),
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

    mh = comp.get("mangohud") or {}
    if mh.get("base_present") or mh.get("head_present"):
        bmh, hmh, dmh = mh.get("base") or {}, mh.get("head") or {}, mh.get("delta") or {}
        mh_rows = [
            ("GPU Load med", "gpu_load_med_pct", "%"),
            ("CPU Load med", "cpu_load_med_pct", "%"),
            ("VRAM Used med", "vram_used_mb_med", " MB"),
            ("VRAM Used max", "vram_used_mb_max", " MB"),
            ("System RAM med", "ram_used_mb_med", " MB"),
            ("System RAM max", "ram_used_mb_max", " MB"),
            ("GPU Temp med", "gpu_temp_med_c", " C"),
            ("GPU Power med", "gpu_power_med_w", " W"),
        ]
        if any(bmh.get(k) is not None or hmh.get(k) is not None for _, k, _ in mh_rows):
            lines.extend([
                "",
                f"| MangoHud Telemetry | {base_label} | {head_label} | Delta |",
                "|---|---:|---:|---:|",
            ])
            for title, key, unit in mh_rows:
                lines.append(
                    f"| {title} | {_fmt_val(bmh.get(key), unit)} | {_fmt_val(hmh.get(key), unit)} | {_fmt_delta(dmh.get(key), unit, 1)} |"
                )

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

    win = comp.get("window") or {}
    if win.get("auto_3d_applied") or float(win.get("base_from_s") or 0) > 0 or float(win.get("head_from_s") or 0) > 0 or win.get("to_s") is not None:
        to_part = f" to {win['to_s']}s" if win.get("to_s") is not None else "+"
        mode_tag = "auto_3d" if win.get("auto_3d_applied") else "windowed"
        lines.append("")
        lines.append(f"_Window ({mode_tag}): base={win.get('base_from_s', 0)}s{to_part}, head={win.get('head_from_s', 0)}s{to_part}_")

    return "\n".join(lines) + "\n"
