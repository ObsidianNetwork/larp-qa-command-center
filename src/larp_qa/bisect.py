"""1-command paired A/B comparator and binary-search commit bisect engine.

Supports offline run-dir evaluation (`runs_map`) as well as pluggable external
`--runner` command hooks, enforcing sealed-build provenance (`larp-seal.json`)
and deterministic `KEEP` / `HOLD` / `INCONCLUSIVE` gating across PresentMon and
`play.log` (`prep_3d_med`, `non_prep_cpu`, `shared_mb`, `shader_cache_misses`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import subprocess
from typing import Any, Callable

from larp_qa import presentmon, seal, triage


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class VerdictPolicy:
    """Thresholds controlling `KEEP` vs `HOLD` regression gating."""

    max_fps_drop_pct: float = 5.0
    max_cpu_busy_delta_ms: float = 1.5
    max_gpu_busy_delta_ms: float = 1.5
    max_prep_delta_ms: float = 0.5
    allow_prep_overlap_override: bool = True
    prep_overlap_min_gain_ratio: float = 2.0
    max_non_prep_cpu_delta_ms: float = 1.5
    max_shared_mb_delta: float = 64.0
    max_shared_peak_mb_delta: float = 256.0
    max_cache_misses: int = 0
    max_crashes: int = 0
    require_pose_matched: bool = True


def _load_batch_pose_ok(run_dir: Path) -> bool | None:
    if not run_dir.is_dir():
        return None
    bf = run_dir / "batch_4scene_summary.json"
    if not bf.is_file():
        return None
    try:
        data = json.loads(bf.read_text(encoding="utf-8"))
        return bool(data.get("all_pose_matched", True)) and not bool(data.get("any_orbit_detected", False))
    except (OSError, json.JSONDecodeError):
        return None


def evaluate_ab_verdict(
    comp: dict[str, Any],
    *,
    policy: VerdictPolicy | None = None,
    head_triage: dict[str, Any] | None = None,
    pose_matched: bool | None = None,
) -> dict[str, Any]:
    """Return deterministic `KEEP` / `HOLD` / `INCONCLUSIVE` verdict from a `compare_runs` result."""
    pol = policy or VerdictPolicy()
    if not comp.get("ok"):
        return {"verdict": "INCONCLUSIVE", "hold": True, "reasons": ["missing_or_empty_presentmon_frames"], "policy": asdict(pol)}

    reasons: list[str] = []
    extra_warnings: list[dict[str, Any]] = list(comp.get("warnings") or [])
    b, h, d = comp["base"], comp["head"], comp["delta"]

    b_fps = b.get("fps_mean")
    h_fps = h.get("fps_mean")
    if b_fps and h_fps is not None and b_fps > 0:
        drop_pct = 100.0 * (float(b_fps) - float(h_fps)) / float(b_fps)
        if drop_pct > pol.max_fps_drop_pct:
            reasons.append(f"fps_drop_pct={drop_pct:.2f}% > {pol.max_fps_drop_pct:.1f}%")

    d_cpu = d.get("cpu_busy_med_ms")
    if d_cpu is not None and float(d_cpu) > pol.max_cpu_busy_delta_ms:
        reasons.append(f"cpu_busy_delta={float(d_cpu):+.2f}ms > {pol.max_cpu_busy_delta_ms:+.2f}ms")

    d_gpu = d.get("gpu_busy_med_ms")
    if d_gpu is not None and float(d_gpu) > pol.max_gpu_busy_delta_ms:
        reasons.append(f"gpu_busy_delta={float(d_gpu):+.2f}ms > {pol.max_gpu_busy_delta_ms:+.2f}ms")

    pl = comp.get("play_log") or {}
    pd = pl.get("delta") or {}
    dec = pl.get("decomposition") or {}
    hp = (pl.get("head") or {}).get("pipelines") or {}

    bf = (pl.get("base") or {}).get("frame_3d") or {}
    hf = (pl.get("head") or {}).get("frame_3d") or {}
    d_prep = pd.get("prep_3d_med_ms")
    if d_prep is not None and float(d_prep) > pol.max_prep_delta_ms:
        prep_val = float(d_prep)
        d_ft_p50 = d.get("ft_p50_ms")
        b_p95 = bf.get("prep_3d_p95_ms")
        h_p95 = hf.get("prep_3d_p95_ms")
        p95_ok = (b_p95 is None or h_p95 is None or float(h_p95) <= float(b_p95))
        scenes_map = comp.get("scenes") or {}
        scenes_ok = True
        if scenes_map:
            for sc in scenes_map.values():
                sd = sc.get("delta") or {}
                s_ft = sd.get("ft_p50_ms")
                s_gpu = sd.get("gpu_busy_med_ms")
                if s_ft is None or float(s_ft) >= 0.0 or s_gpu is None or float(s_gpu) >= 0.0:
                    scenes_ok = False
                    break
        overlap_win = (
            pol.allow_prep_overlap_override
            and p95_ok
            and d_ft_p50 is not None
            and float(d_ft_p50) <= -pol.prep_overlap_min_gain_ratio * prep_val
            and d_gpu is not None
            and float(d_gpu) < 0.0
            and scenes_ok
        )
        if overlap_win:
            extra_warnings.append({
                "code": "PREP_OVERLAP_NET_WIN",
                "severity": "info",
                "detail": (
                    f"prep_3d_med {prep_val:+.2f}ms offset by net win "
                    f"(ft_p50 {float(d_ft_p50):+.2f}ms, gpu_busy {float(d_gpu):+.2f}ms, prep_p95 non-regressing)"
                ),
            })
        else:
            reasons.append(f"prep_3d_med_delta={prep_val:+.2f}ms > {pol.max_prep_delta_ms:+.2f}ms")

    d_non_prep = dec.get("delta_non_prep_cpu_ms")
    if d_non_prep is not None and float(d_non_prep) > pol.max_non_prep_cpu_delta_ms:
        reasons.append(f"non_prep_cpu_delta={float(d_non_prep):+.2f}ms > {pol.max_non_prep_cpu_delta_ms:+.2f}ms")

    d_shared_med = pd.get("shared_3d_med_mb")
    d_shared_max = pd.get("shared_max_mb")
    if d_shared_med is not None and float(d_shared_med) > pol.max_shared_mb_delta:
        reasons.append(f"shared_3d_med_delta={float(d_shared_med):+.1f}MB > {pol.max_shared_mb_delta:+.1f}MB")
    elif d_shared_max is not None and float(d_shared_max) > pol.max_shared_peak_mb_delta:
        reasons.append(f"shared_max_delta={float(d_shared_max):+.1f}MB > {pol.max_shared_peak_mb_delta:+.1f}MB")
    elif d_shared_med is None and d_shared_max is not None and float(d_shared_max) > pol.max_shared_mb_delta:
        reasons.append(f"shared_max_delta={float(d_shared_max):+.1f}MB > {pol.max_shared_mb_delta:+.1f}MB")
    elif d_shared_max is not None and float(d_shared_max) > pol.max_shared_mb_delta:
        extra_warnings.append({
            "code": "SHARED_PEAK_SPIKE_ONLY",
            "severity": "warn",
            "detail": (
                f"transient shared_max_delta={float(d_shared_max):+.1f}MB "
                f"(steady shared_3d_med_delta={float(d_shared_med):+.1f}MB <= {pol.max_shared_mb_delta:+.1f}MB)"
            ),
        })

    misses = hp.get("shader_cache_misses")
    if misses is not None and int(misses) > pol.max_cache_misses:
        reasons.append(f"shader_cache_misses={int(misses)} > {pol.max_cache_misses}")

    if head_triage is not None and int(head_triage.get("crash_count") or 0) > pol.max_crashes:
        reasons.append(f"crashes={int(head_triage['crash_count'])} > {pol.max_crashes}")

    if pol.require_pose_matched and pose_matched is False:
        reasons.append("pose_mismatch_or_orbit_detected")

    verdict = "HOLD" if reasons else "KEEP"
    return {
        "verdict": verdict,
        "hold": bool(reasons),
        "reasons": reasons,
        "warnings": extra_warnings,
        "policy": asdict(pol),
    }


def _resolve_seal_meta(seal_or_build: str | Path | None) -> dict[str, Any] | None:
    if not seal_or_build:
        return None
    p = Path(seal_or_build)
    if not (p / "larp-seal.json").is_file():
        return None
    chk = seal.check_seal(p)
    return {
        "seal_dir": str(p),
        "ok": chk["ok"],
        "tag": chk["checks"].get("tag"),
        "commit_sha": chk["checks"].get("commit_sha"),
        "executable_sha256": chk["checks"].get("executable_sha256"),
    }


def _invoke_runner(
    runner_cmd: str,
    *,
    label: str,
    commit: str,
    seal_dir: Path | None,
    out_dir: Path,
    adapter: str | None = None,
    worker: str | None = None,
) -> Path:
    """Invoke a user-supplied runner hook (`{label}`, `{commit}`, `{seal_dir}`, `{out_dir}`, `{adapter}`, `{worker}`)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    subs = {
        "label": label,
        "commit": commit,
        "seal_dir": str(seal_dir) if seal_dir else "",
        "out_dir": str(out_dir),
        "adapter": adapter or "",
        "worker": worker or "",
    }
    args = [part.format(**subs) for part in shlex.split(runner_cmd, posix=(Path("/").anchor == "/"))]
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"runner failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return out_dir


def run_ab_compare(
    base_ref: str | Path,
    head_ref: str | Path,
    *,
    base_seal: str | Path | None = None,
    head_seal: str | Path | None = None,
    commit_range: str | None = None,
    runner_cmd: str | None = None,
    out_dir: str | Path | None = None,
    adapter: str | None = None,
    worker: str | None = None,
    from_s: float = 0.0,
    to_s: float | None = None,
    stale_control_hours: float = 2.0,
    policy: VerdictPolicy | None = None,
    runner_fn: Callable[..., Path] | None = None,
) -> dict[str, Any]:
    """Compare a baseline vs candidate run (or generate via `--runner`) and emit an A/B verdict."""
    b_path = Path(base_ref)
    h_path = Path(head_ref)

    if runner_cmd or runner_fn:
        invoker = runner_fn or _invoke_runner
        work_root = Path(out_dir) if out_dir else Path.cwd() / "ab_runs"
        if not b_path.exists():
            b_path = invoker(
                runner_cmd or "",
                label="base",
                commit=str(base_ref),
                seal_dir=Path(base_seal) if base_seal else None,
                out_dir=work_root / "base",
                adapter=adapter,
                worker=worker,
            )
        if not h_path.exists():
            h_path = invoker(
                runner_cmd or "",
                label="head",
                commit=str(head_ref),
                seal_dir=Path(head_seal) if head_seal else None,
                out_dir=work_root / "head",
                adapter=adapter,
                worker=worker,
            )

    comp = presentmon.compare_runs(b_path, h_path, from_s=from_s, to_s=to_s, stale_control_hours=stale_control_hours)
    h_triage = triage.triage_run(h_path) if h_path.is_dir() else None
    pose_ok = _load_batch_pose_ok(h_path) if h_path.is_dir() else None
    verdict = evaluate_ab_verdict(comp, policy=policy, head_triage=h_triage, pose_matched=pose_ok)
    md = presentmon.format_compare_markdown(comp, base_label=b_path.name, head_label=h_path.name)

    b_seal_meta = _resolve_seal_meta(base_seal)
    h_seal_meta = _resolve_seal_meta(head_seal)
    payload: dict[str, Any] = {
        "ok": comp["ok"],
        "schema": 1,
        "timestamp_utc": _utc_now(),
        "base_ref": str(base_ref),
        "head_ref": str(head_ref),
        "base_seal": b_seal_meta,
        "head_seal": h_seal_meta,
        "provenance": {
            "commit_range": commit_range,
            "base_commit": (b_seal_meta or {}).get("commit_sha"),
            "head_commit": (h_seal_meta or {}).get("commit_sha"),
        },
        "worker": worker,
        "adapter": adapter,
        "verdict": verdict,
        "compare": comp,
        "head_triage": h_triage,
        "markdown": md,
    }
    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "ab_verdict.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        (od / "ab_verdict.md").write_text(md, encoding="utf-8", newline="\n")
    return payload


def bisect_builds(
    commits: list[str],
    *,
    baseline_run: str | Path,
    runs_map: dict[str, str | Path] | None = None,
    builds_dir: str | Path | None = None,
    runner_cmd: str | None = None,
    out_dir: str | Path | None = None,
    adapter: str | None = None,
    worker: str | None = None,
    from_s: float = 0.0,
    to_s: float | None = None,
    stale_control_hours: float = 2.0,
    interleaved: bool = False,
    policy: VerdictPolicy | None = None,
    runner_fn: Callable[..., Path] | None = None,
) -> dict[str, Any]:
    """Binary-search an ordered `[good, ..., bad]` commit/tag list to isolate the first regressed entry."""
    if len(commits) < 2:
        raise ValueError("bisect requires at least 2 ordered commits/tags [good, ..., bad]")

    base_p = Path(baseline_run)
    rmap = {str(k): Path(v) for k, v in (runs_map or {}).items()}
    broot = Path(builds_dir) if builds_dir else None
    invoker = runner_fn or (_invoke_runner if runner_cmd else None)

    steps: list[dict[str, Any]] = []
    cache: dict[str, dict[str, Any]] = {}

    def _eval_candidate(commit: str) -> dict[str, Any]:
        if commit in cache:
            return cache[commit]
        seal_dir = (broot / commit) if (broot and (broot / commit / "larp-seal.json").is_file()) else None
        pair_base = base_p
        if interleaved and invoker is not None:
            ctrl_out = (Path(out_dir) / "runs" / f"ctrl_{commit}") if out_dir else Path.cwd() / "bisect_runs" / f"ctrl_{commit}"
            pair_base = invoker(
                runner_cmd or "",
                label=f"ctrl_{commit}",
                commit="baseline",
                seal_dir=None,
                out_dir=ctrl_out,
                adapter=adapter,
                worker=worker,
            )
        run_dir = rmap.get(commit)
        if run_dir is None:
            if invoker is None:
                raise FileNotFoundError(f"no run dir mapped for {commit!r} and no runner configured")
            run_out = (Path(out_dir) / "runs" / commit) if out_dir else Path.cwd() / "bisect_runs" / commit
            run_dir = invoker(
                runner_cmd or "",
                label=commit,
                commit=commit,
                seal_dir=seal_dir,
                out_dir=run_out,
                adapter=adapter,
                worker=worker,
            )
        ab = run_ab_compare(
            pair_base,
            run_dir,
            head_seal=seal_dir,
            commit_range=f"{commits[0]}..{commit}",
            adapter=adapter,
            worker=worker,
            from_s=from_s,
            to_s=to_s,
            stale_control_hours=stale_control_hours,
            policy=policy,
        )
        step_rec = {
            "commit": commit,
            "control_dir": str(pair_base),
            "run_dir": str(run_dir),
            "verdict": ab["verdict"]["verdict"],
            "hold": ab["verdict"]["hold"],
            "reasons": ab["verdict"]["reasons"],
            "warnings": ab["verdict"].get("warnings", []),
            "fps_delta": ab["compare"]["delta"].get("fps_mean"),
            "cpu_busy_delta_ms": ab["compare"]["delta"].get("cpu_busy_med_ms"),
            "prep_delta_ms": (ab["compare"].get("play_log") or {}).get("delta", {}).get("prep_3d_med_ms"),
            "non_prep_cpu_delta_ms": (ab["compare"].get("play_log") or {}).get("decomposition", {}).get("delta_non_prep_cpu_ms"),
            "shared_max_delta_mb": (ab["compare"].get("play_log") or {}).get("delta", {}).get("shared_max_mb"),
        }
        cache[commit] = step_rec
        steps.append(step_rec)
        return step_rec

    lo = 0
    hi = len(commits) - 1
    bad_step = _eval_candidate(commits[hi])
    if not bad_step["hold"]:
        res = {
            "ok": True,
            "status": "NO_REGRESSION_AT_HEAD",
            "first_bad": None,
            "last_good": commits[hi],
            "interleaved": bool(interleaved),
            "steps": steps,
        }
    else:
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            mid_step = _eval_candidate(commits[mid])
            if mid_step["hold"]:
                hi = mid
            else:
                lo = mid
        good_step = _eval_candidate(commits[lo]) if commits[lo] not in cache else cache[commits[lo]]
        status = "FIRST_BAD_IS_BASELINE" if good_step["hold"] and lo == 0 else "ISOLATED"
        res = {
            "ok": True,
            "status": status,
            "first_bad": commits[lo] if status == "FIRST_BAD_IS_BASELINE" else commits[hi],
            "last_good": None if status == "FIRST_BAD_IS_BASELINE" else commits[lo],
            "interleaved": bool(interleaved),
            "steps": steps,
            "timestamp_utc": _utc_now(),
        }

    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "bisect_verdict.json").write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8", newline="\n")
    return res
