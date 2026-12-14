"""Structured `play.log` telemetry parser & CPU/memory regression detector.

Extracts steady-state 3D vs boot/loading frame metrics (`preparing`, `copies`,
`on the GPU`, `copying back`, `draws/frame`, `dropped`), DXGI `card` & `shared`
memory series (steady median/end, load-spike max, and creep slope), `shadow`
process RAM & `objects waiting for one to finish`, and pipeline cache
`created_without_blob` / `shader_cache_misses`.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import statistics as st
from typing import Any

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\b")

_FRAME_RE = re.compile(
    r"(?P<fps>\d+(?:\.\d+)?)\s+fps,\s+"
    r"(?P<ms>\d+(?:\.\d+)?)\s+ms/frame\s+"
    r"\((?P<prep>\d+(?:\.\d+)?)\s+ms\s+preparing:\s+"
    r"copies\s+(?P<copy_ms>\d+(?:\.\d+)?)\s+ms\s+(?P<copy_mb>\d+(?:\.\d+)?)\s+MB;\s+"
    r"(?P<gpu_wait>\d+(?:\.\d+)?)\s+ms\s+on\s+the\s+GPU;\s+"
    r"(?P<back_ms>\d+(?:\.\d+)?)\s+ms\s+copying\s+back\s+(?P<back_mb>\d+(?:\.\d+)?)\s+MB\),\s+"
    r"(?P<draws>\d+(?:\.\d+)?)\s+draws/frame;\s+"
    r"dropped\s+per\s+frame:\s+(?P<dropped>\d+(?:\.\d+)?)\s+without\s+a\s+host\s+pipeline\s+"
    r"\((?P<making>\d+)\s+being\s+made\),\s+"
    r"(?P<indirect>\d+(?:\.\d+)?)\s+indirect\s+executions",
    re.IGNORECASE,
)

_CARD_MEM_RE = re.compile(
    r"card\s+memory,\s+the\s+system's\s+count:\s+the\s+card's\s+own\s+in\s+use\s+(?P<card_used>\d+)\s+MB\s+"
    r"of\s+a\s+budget\s+of\s+(?P<card_budget>\d+)\s+MB,\s+"
    r"the\s+PC's\s+shared\s+with\s+the\s+card\s+in\s+use\s+(?P<shared_used>\d+)\s+MB\s+"
    r"of\s+(?P<shared_budget>\d+)\s+MB",
    re.IGNORECASE,
)

_PERIODIC_CARD_MEM_RE = re.compile(
    r"video\s+memory\s+as\s+the\s+system\s+counts\s+it,\s+periodic:\s+"
    r"the\s+card's\s+own:\s+budget\s+(?P<card_budget>\d+)\s+MB,\s+in\s+use\s+(?P<card_used>\d+)\s+MB[^;]*;\s*"
    r"the\s+PC's\s+shared\s+with\s+the\s+card:\s+budget\s+(?P<shared_budget>\d+)\s+MB,\s+in\s+use\s+(?P<shared_used>\d+)\s+MB",
    re.IGNORECASE,
)

_FRAME_RAM_RE = re.compile(r"\bRAM\s+(?P<ram_mb>\d+)\s+MB\b", re.IGNORECASE)
_VERSION_HEADER_RE = re.compile(
    r"^#\s*version=(?P<runtime>[A-Za-z0-9._-]+)\s+(?P<version>\S+)(?:\s+\((?P<commit>[0-9a-fA-F]+)\))?"
    r"(?:\s+console=(?P<console>\S+))?(?:\s+build=(?P<build>\S+))?",
    re.IGNORECASE,
)

_SHADOW_MEM_RE = re.compile(
    r"memory:\s+process\s+(?P<proc_mb>\d+)\s+MB\s+private\s+and\s+resident;\s+"
    r"host\s+copies\s+of\s+title\s+memory\s+(?P<copies_alive>\d+)\s+alive\s+(?P<copies_mb>\d+)\s+MB;\s+"
    r"placed\s+textures\s+kept\s+(?P<placed>\d+);\s+"
    r"snapshot\s+buffers\s+kept\s+(?P<snap_mb>\d+)\s+MB;\s+"
    r"submissions\s+started\s+and\s+not\s+finished\s+(?P<inflight>\d+);\s+"
    r"objects\s+waiting\s+for\s+one\s+to\s+finish\s+(?P<obj_wait>\d+)",
    re.IGNORECASE,
)

_PIPELINES_DONE_RE = re.compile(r"pipelines:\s+every\s+queued\s+one\s+is\s+made", re.IGNORECASE)
_KV_INT_RE = re.compile(r"\b([a-z0-9_]+)=(\d+)\b")
_DIAG_LINE_RE = re.compile(r"(?:\bdiagnostics?\b(?:\s+timing)?\s*[:|]|\[diagnostics?\])", re.IGNORECASE)
_DIAG_MS_RE = re.compile(r"\b([a-z][a-z0-9_.-]*)\s*[=:]\s*(\d+(?:\.\d+)?)\s*ms\b", re.IGNORECASE)
_EPOCH_KV_RE = re.compile(r"\bepoch_mismatch(?:_fallbacks)?=(\d+)\b", re.IGNORECASE)
_EPOCH_MISMATCH_RE = re.compile(r"\bepoch[\s_-]*mismatch(?:es)?(?:\b|[^\n]*\bfallback)", re.IGNORECASE)

DEFAULT_3D_MIN_DRAWS = 100


def find_play_log(run_or_log: str | Path) -> Path | None:
    """Locate a play log (`play.log`, `minixs-play-*.log`, or `session.log`) in a directory or return the file directly."""
    p = Path(run_or_log)
    if p.is_file():
        return p
    if p.is_dir():
        for cand in (p / "play.log", p / "logs" / "play.log", p / "session.log", p / "logs" / "session.log"):
            if cand.is_file():
                return cand
        for parent in (p, p / "logs"):
            if parent.is_dir():
                matches = [f for f in parent.glob("minixs-play-*.log") if f.is_file()]
                if matches:
                    return max(matches, key=lambda f: (f.stat().st_mtime, f.name))
    return None


def _parse_ts(line: str) -> float | None:
    m = _TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _med(vals: list[float], digits: int = 2) -> float | None:
    return round(float(st.median(vals)), digits) if vals else None


def _p95(vals: list[float], digits: int = 2) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(0.95 * (len(s) - 1)))))
    return round(float(s[idx]), digits)


def _slope_mb_per_min(samples: list[tuple[float | None, float]]) -> float | None:
    """Linear slope (MB/min) over timestamped steady-3D samples."""
    pts = [(t, v) for t, v in samples if t is not None]
    if len(pts) < 2:
        return None
    t0 = pts[0][0]
    xs = [(t - t0) / 60.0 for t, _ in pts]
    ys = [v for _, v in pts]
    span = xs[-1] - xs[0]
    if span < 0.05:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-12:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    return round(float(slope), 2)


def parse_play_log(run_or_log: str | Path, *, min_3d_draws: int = DEFAULT_3D_MIN_DRAWS) -> dict[str, Any]:
    """Parse `play.log` into steady-3D vs load-spike frame, memory, and pipeline metrics."""
    log_path = find_play_log(run_or_log)
    if log_path is None:
        return {"present": False, "path": None}

    in_3d = False
    first_ts: float | None = None
    first_3d_ts: float | None = None
    boot_frames: list[dict[str, float]] = []
    steady_frames: list[dict[str, float]] = []
    mem_load_card: list[float] = []
    mem_load_shared: list[float] = []
    mem_3d_card: list[float] = []
    mem_3d_shared: list[tuple[float | None, float]] = []
    card_budget_mb: int | None = None
    shared_budget_mb: int | None = None
    all_card: list[float] = []
    all_shared: list[float] = []

    proc_vals: list[float] = []
    proc_3d_vals: list[float] = []
    ram_vals: list[float] = []
    ram_3d_vals: list[float] = []
    copies_mb_vals: list[float] = []
    copies_alive_vals: list[int] = []
    placed_vals: list[int] = []
    snap_mb_vals: list[float] = []
    inflight_vals: list[int] = []
    obj_wait_vals: list[int] = []

    version_info: dict[str, str | None] | None = None
    pipeline_stats: dict[str, int] = {}
    diag_samples: dict[str, list[float]] = {}
    diag_line_count = 0
    epoch_mismatch_kv: int | None = None
    epoch_mismatch_events = 0

    for raw in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = _ANSI_RE.sub("", raw).strip()
        if not line:
            continue
        if version_info is None:
            m_ver = _VERSION_HEADER_RE.match(line)
            if m_ver:
                version_info = {
                    "runtime": m_ver.group("runtime"),
                    "version": m_ver.group("version"),
                    "commit": m_ver.group("commit"),
                    "console": m_ver.group("console"),
                    "build": m_ver.group("build"),
                }
                continue
        ts = _parse_ts(line)
        if ts is not None and first_ts is None:
            first_ts = ts

        m_ep_kv = _EPOCH_KV_RE.search(line)
        if m_ep_kv:
            epoch_mismatch_kv = max(epoch_mismatch_kv or 0, int(m_ep_kv.group(1)))
        elif _EPOCH_MISMATCH_RE.search(line):
            epoch_mismatch_events += 1

        if _DIAG_LINE_RE.search(line):
            diag_line_count += 1
            for k, val_str in _DIAG_MS_RE.findall(line):
                diag_samples.setdefault(k.lower(), []).append(float(val_str))

        m_f = _FRAME_RE.search(line)
        if m_f:
            rec = {k: float(v) for k, v in m_f.groupdict().items()}
            if rec["draws"] >= float(min_3d_draws):
                in_3d = True
                if ts is not None and first_3d_ts is None:
                    first_3d_ts = ts
                steady_frames.append(rec)
            else:
                if in_3d:
                    # Keep post-entry low-draw intervals out of steady 3D medians.
                    boot_frames.append(rec)
                else:
                    boot_frames.append(rec)
            m_ram = _FRAME_RAM_RE.search(line)
            if m_ram:
                rm = float(m_ram.group("ram_mb"))
                ram_vals.append(rm)
                if in_3d:
                    ram_3d_vals.append(rm)
            continue

        m_c = _CARD_MEM_RE.search(line) or _PERIODIC_CARD_MEM_RE.search(line)
        if m_c:
            cu = float(m_c.group("card_used"))
            cb = int(m_c.group("card_budget"))
            su = float(m_c.group("shared_used"))
            sb = int(m_c.group("shared_budget"))
            card_budget_mb = cb
            shared_budget_mb = sb
            all_card.append(cu)
            all_shared.append(su)
            if in_3d:
                mem_3d_card.append(cu)
                mem_3d_shared.append((ts, su))
            else:
                mem_load_card.append(cu)
                mem_load_shared.append(su)
            continue

        m_s = _SHADOW_MEM_RE.search(line)
        if m_s:
            pm = float(m_s.group("proc_mb"))
            proc_vals.append(pm)
            if in_3d:
                proc_3d_vals.append(pm)
            copies_alive_vals.append(int(m_s.group("copies_alive")))
            copies_mb_vals.append(float(m_s.group("copies_mb")))
            placed_vals.append(int(m_s.group("placed")))
            snap_mb_vals.append(float(m_s.group("snap_mb")))
            inflight_vals.append(int(m_s.group("inflight")))
            obj_wait_vals.append(int(m_s.group("obj_wait")))
            continue

        if _PIPELINES_DONE_RE.search(line):
            for k, v in _KV_INT_RE.findall(line):
                pipeline_stats[k] = int(v)

    steady_shared_vals = [v for _, v in mem_3d_shared]
    steady_3d_start_s = (
        round(max(0.0, first_3d_ts - first_ts), 2)
        if (first_ts is not None and first_3d_ts is not None)
        else None
    )
    eff_proc_vals = proc_vals or ram_vals
    eff_proc_3d_vals = proc_3d_vals or ram_3d_vals
    return {
        "present": True,
        "path": str(log_path),
        "version_info": version_info,
        "samples": {
            "boot_frames": len(boot_frames),
            "steady_3d_frames": len(steady_frames),
            "steady_3d_start_s": steady_3d_start_s,
            "memory_samples": len(all_shared),
            "shadow_samples": len(proc_vals),
        },
        "frame_3d": {
            "fps_med": _med([r["fps"] for r in steady_frames], 2),
            "ms_med": _med([r["ms"] for r in steady_frames], 2),
            "prep_3d_med_ms": _med([r["prep"] for r in steady_frames], 2),
            "prep_3d_p95_ms": _p95([r["prep"] for r in steady_frames], 2),
            "copies_3d_med_ms": _med([r["copy_ms"] for r in steady_frames], 2),
            "copies_3d_med_mb": _med([r["copy_mb"] for r in steady_frames], 2),
            "gpu_wait_3d_med_ms": _med([r["gpu_wait"] for r in steady_frames], 2),
            "copy_back_3d_med_ms": _med([r["back_ms"] for r in steady_frames], 2),
            "draws_3d_med": _med([r["draws"] for r in steady_frames], 0),
            "dropped_3d_med": _med([r["dropped"] for r in steady_frames], 1),
        },
        "memory": {
            "card_budget_mb": card_budget_mb,
            "card_load_max_mb": round(max(mem_load_card), 1) if mem_load_card else None,
            "card_3d_med_mb": _med(mem_3d_card, 1),
            "card_max_mb": round(max(all_card), 1) if all_card else None,
            "card_end_mb": round(all_card[-1], 1) if all_card else None,
            "shared_budget_mb": shared_budget_mb,
            "shared_load_max_mb": round(max(mem_load_shared), 1) if mem_load_shared else None,
            "shared_3d_med_mb": _med(steady_shared_vals, 1),
            "shared_3d_end_mb": round(steady_shared_vals[-1], 1) if steady_shared_vals else None,
            "shared_max_mb": round(max(all_shared), 1) if all_shared else None,
            "shared_creep_mb_per_min": _slope_mb_per_min(mem_3d_shared),
            "process_med_mb": _med(eff_proc_3d_vals or eff_proc_vals, 1),
            "process_max_mb": round(max(eff_proc_vals), 1) if eff_proc_vals else None,
            "process_end_mb": round(eff_proc_vals[-1], 1) if eff_proc_vals else None,
            "host_copies_alive_max": max(copies_alive_vals) if copies_alive_vals else None,
            "host_copies_mb_max": round(max(copies_mb_vals), 1) if copies_mb_vals else None,
            "placed_textures_max": max(placed_vals) if placed_vals else None,
            "snapshot_buffers_mb_max": round(max(snap_mb_vals), 1) if snap_mb_vals else None,
            "submissions_inflight_max": max(inflight_vals) if inflight_vals else None,
            "objects_waiting_max": max(obj_wait_vals) if obj_wait_vals else None,
            "objects_waiting_end": obj_wait_vals[-1] if obj_wait_vals else None,
        },
        "pipelines": {
            "made": pipeline_stats.get("made"),
            "resident_graphics": pipeline_stats.get("resident_graphics"),
            "loaded_with_blob": pipeline_stats.get("loaded_with_blob"),
            "skipped_with_blob": pipeline_stats.get("skipped_with_blob"),
            "created_without_blob": pipeline_stats.get("created_without_blob"),
            "shader_cache_hits": pipeline_stats.get("shader_cache_hits"),
            "shader_cache_misses": pipeline_stats.get("shader_cache_misses"),
            "pipeline_queue_peak": pipeline_stats.get("pipeline_queue_peak"),
        },
        "diagnostics": {
            "present": bool(diag_samples or epoch_mismatch_kv is not None or epoch_mismatch_events > 0),
            "sample_lines": diag_line_count,
            "epoch_mismatch_fallbacks": epoch_mismatch_kv if epoch_mismatch_kv is not None else (epoch_mismatch_events if epoch_mismatch_events > 0 else 0),
            "timings_med_ms": {k: _med(vals, 2) for k, vals in sorted(diag_samples.items())},
        },
    }


def _delta(b: float | int | None, h: float | int | None, digits: int = 2) -> float | None:
    if b is None or h is None:
        return None
    return round(float(h) - float(b), digits)


def _non_prep_cpu(cpu_busy_ms: float | None, prep_ms: float | None) -> float | None:
    if cpu_busy_ms is None or prep_ms is None:
        return None
    return round(float(cpu_busy_ms) - float(prep_ms), 2)


def compare_play_logs(
    base_metrics: dict[str, Any] | None,
    head_metrics: dict[str, Any] | None,
    *,
    base_cpu_busy_ms: float | None = None,
    head_cpu_busy_ms: float | None = None,
    base_gpu_busy_ms: float | None = None,
    head_gpu_busy_ms: float | None = None,
) -> dict[str, Any]:
    """Compare two `parse_play_log` dicts, decompose `non_prep_cpu_ms`, and flag regressions."""
    b = base_metrics if isinstance(base_metrics, dict) and base_metrics.get("present") else {}
    h = head_metrics if isinstance(head_metrics, dict) and head_metrics.get("present") else {}
    if not b and not h:
        return {"present": False, "delta": {}, "decomposition": {}, "flags": []}

    bf, hf = b.get("frame_3d", {}), h.get("frame_3d", {})
    bm, hm = b.get("memory", {}), h.get("memory", {})
    bp, hp = b.get("pipelines", {}), h.get("pipelines", {})
    bd, hd = b.get("diagnostics", {}), h.get("diagnostics", {})

    b_prep = bf.get("prep_3d_med_ms")
    h_prep = hf.get("prep_3d_med_ms")
    b_non_prep = _non_prep_cpu(base_cpu_busy_ms, b_prep)
    h_non_prep = _non_prep_cpu(head_cpu_busy_ms, h_prep)

    bd_timings = bd.get("timings_med_ms") or {}
    hd_timings = hd.get("timings_med_ms") or {}
    diag_deltas: dict[str, float | None] = {}
    for k in sorted(set(bd_timings) | set(hd_timings)):
        diag_deltas[k] = _delta(bd_timings.get(k), hd_timings.get(k), 2)

    delta = {
        "prep_3d_med_ms": _delta(b_prep, h_prep, 2),
        "non_prep_cpu_ms": _delta(b_non_prep, h_non_prep, 2),
        "copies_3d_med_ms": _delta(bf.get("copies_3d_med_ms"), hf.get("copies_3d_med_ms"), 2),
        "gpu_wait_3d_med_ms": _delta(bf.get("gpu_wait_3d_med_ms"), hf.get("gpu_wait_3d_med_ms"), 2),
        "copy_back_3d_med_ms": _delta(bf.get("copy_back_3d_med_ms"), hf.get("copy_back_3d_med_ms"), 2),
        "shared_3d_med_mb": _delta(bm.get("shared_3d_med_mb"), hm.get("shared_3d_med_mb"), 1),
        "shared_max_mb": _delta(bm.get("shared_max_mb"), hm.get("shared_max_mb"), 1),
        "card_3d_med_mb": _delta(bm.get("card_3d_med_mb"), hm.get("card_3d_med_mb"), 1),
        "card_max_mb": _delta(bm.get("card_max_mb"), hm.get("card_max_mb"), 1),
        "process_max_mb": _delta(bm.get("process_max_mb"), hm.get("process_max_mb"), 1),
        "objects_waiting_max": _delta(bm.get("objects_waiting_max"), hm.get("objects_waiting_max"), 0),
        "created_without_blob": _delta(bp.get("created_without_blob"), hp.get("created_without_blob"), 0),
        "shader_cache_misses": _delta(bp.get("shader_cache_misses"), hp.get("shader_cache_misses"), 0),
        "epoch_mismatch_fallbacks": _delta(bd.get("epoch_mismatch_fallbacks"), hd.get("epoch_mismatch_fallbacks"), 0),
    }

    flags: list[dict[str, Any]] = []
    d_shared_max = delta["shared_max_mb"]
    d_shared_med = delta["shared_3d_med_mb"]
    creep = hm.get("shared_creep_mb_per_min")
    if (d_shared_max is not None and d_shared_max >= 64.0) or (d_shared_med is not None and d_shared_med >= 64.0):
        flags.append({
            "code": "SHARED_MEM_CREEP",
            "severity": "warn" if (max(d_shared_max or 0.0, d_shared_med or 0.0) < 256.0) else "high",
            "detail": f"shared GPU MB delta med={d_shared_med:+.1f} max={d_shared_max:+.1f}" if (d_shared_med is not None and d_shared_max is not None) else f"shared GPU MB increased",
        })
    elif creep is not None and creep >= 20.0:
        flags.append({
            "code": "SHARED_MEM_CREEP",
            "severity": "warn",
            "detail": f"steady 3D shared RAM creep +{creep:.1f} MB/min",
        })

    d_prep = delta["prep_3d_med_ms"]
    if d_prep is not None and d_prep >= 0.5:
        flags.append({
            "code": "PREP_TIME_REGRESSION",
            "severity": "high" if d_prep >= 1.5 else "warn",
            "detail": f"prep_3d_med {b_prep} -> {h_prep} ms ({d_prep:+.2f} ms)",
        })

    d_non_prep = delta["non_prep_cpu_ms"]
    if d_non_prep is not None and d_non_prep >= 1.5:
        flags.append({
            "code": "NON_PREP_CPU_REGRESSION",
            "severity": "high" if d_non_prep >= 3.0 else "warn",
            "detail": f"non_prep_cpu {b_non_prep} -> {h_non_prep} ms ({d_non_prep:+.2f} ms outside Host::prepare)",
        })

    d_gpu = _delta(base_gpu_busy_ms, head_gpu_busy_ms, 2)
    if d_gpu is not None and d_gpu >= 0.75:
        flags.append({
            "code": "GPU_BUSY_REGRESSION",
            "severity": "warn" if d_gpu < 2.0 else "high",
            "detail": f"gpu_busy_med {base_gpu_busy_ms} -> {head_gpu_busy_ms} ms ({d_gpu:+.2f} ms)",
        })

    h_wait = hm.get("objects_waiting_max")
    d_wait = delta["objects_waiting_max"]
    if h_wait is not None and ((d_wait is not None and d_wait >= 10) or (b and h_wait > (bm.get("objects_waiting_max") or 0) + 10)):
        flags.append({
            "code": "OBJECTS_WAITING_SPIKE",
            "severity": "warn",
            "detail": f"objects_waiting_max {bm.get('objects_waiting_max')} -> {h_wait}",
        })

    h_miss = hp.get("shader_cache_misses")
    if h_miss is not None and h_miss > 0:
        flags.append({
            "code": "SHADER_CACHE_MISS",
            "severity": "high",
            "detail": f"head shader_cache_misses={h_miss}",
        })

    h_cwb = hp.get("created_without_blob")
    d_cwb = delta["created_without_blob"]
    if h_cwb is not None and h_cwb > 0 and (d_cwb is None or d_cwb > 0):
        flags.append({
            "code": "CREATED_WITHOUT_BLOB",
            "severity": "warn",
            "detail": f"head created_without_blob={h_cwb}",
        })

    h_ep = hd.get("epoch_mismatch_fallbacks") or 0
    if h_ep > 0:
        flags.append({
            "code": "EPOCH_MISMATCH_FALLBACK",
            "severity": "warn",
            "detail": f"head epoch_mismatch_fallbacks={h_ep}",
        })

    return {
        "present": bool(b and h),
        "base_present": bool(b),
        "head_present": bool(h),
        "base": b,
        "head": h,
        "delta": delta,
        "diagnostics": {
            "base": bd,
            "head": hd,
            "timings_delta_ms": diag_deltas,
        },
        "decomposition": {
            "base_cpu_busy_ms": base_cpu_busy_ms,
            "head_cpu_busy_ms": head_cpu_busy_ms,
            "base_prep_3d_med_ms": b_prep,
            "head_prep_3d_med_ms": h_prep,
            "base_non_prep_cpu_ms": b_non_prep,
            "head_non_prep_cpu_ms": h_non_prep,
            "delta_non_prep_cpu_ms": d_non_prep,
            "base_gpu_busy_med_ms": base_gpu_busy_ms,
            "head_gpu_busy_med_ms": head_gpu_busy_ms,
            "delta_gpu_busy_med_ms": d_gpu,
        },
        "flags": flags,
    }
