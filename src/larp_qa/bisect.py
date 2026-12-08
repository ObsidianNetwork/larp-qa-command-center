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
    allow_prep_shift_advisory: bool = True
    allow_non_prep_arithmetic_advisory: bool = True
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

    fps_regressed = False
    b_fps = b.get("fps_mean")
    h_fps = h.get("fps_mean")
    if b_fps and h_fps is not None and b_fps > 0:
        drop_pct = 100.0 * (float(b_fps) - float(h_fps)) / float(b_fps)
        if drop_pct > pol.max_fps_drop_pct:
            fps_regressed = True
            reasons.append(f"fps_drop_pct={drop_pct:.2f}% > {pol.max_fps_drop_pct:.1f}%")

    d_cpu = d.get("cpu_busy_med_ms")
    if d_cpu is not None and float(d_cpu) > pol.max_cpu_busy_delta_ms:
        reasons.append(f"cpu_busy_delta={float(d_cpu):+.2f}ms > {pol.max_cpu_busy_delta_ms:+.2f}ms")

    gpu_regressed = False
    d_gpu = d.get("gpu_busy_med_ms")
    if d_gpu is not None and float(d_gpu) > pol.max_gpu_busy_delta_ms:
        gpu_regressed = True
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
        fps_up = b_fps is not None and h_fps is not None and float(h_fps) > float(b_fps)
        ft_down = d_ft_p50 is not None and float(d_ft_p50) < 0.0
        fps_ok = b_fps is None or h_fps is None or float(h_fps) > float(b_fps)
        ft_ok = d_ft_p50 is None or float(d_ft_p50) < 0.0
        prep_shifted_off_title = (
            pol.allow_prep_shift_advisory
            and d_cpu is not None
            and float(d_cpu) < -prep_val
            and (fps_up or ft_down)
            and fps_ok
            and ft_ok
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
        elif prep_shifted_off_title:
            extra_warnings.append({
                "code": "PREP_SHIFTED_OFF_TITLE_THREADS",
                "severity": "info",
                "detail": (
                    f"prep_3d_med {prep_val:+.2f}ms shifted off title threads "
                    f"(net CPUBusy {float(d_cpu):+.2f}ms, ft_p50 {d_ft_p50 if d_ft_p50 is not None else 'n/a'}ms)"
                ),
            })
        else:
            reasons.append(f"prep_3d_med_delta={prep_val:+.2f}ms > {pol.max_prep_delta_ms:+.2f}ms")

    d_non_prep = dec.get("delta_non_prep_cpu_ms")
    if d_non_prep is not None and float(d_non_prep) > pol.max_non_prep_cpu_delta_ms:
        non_prep_val = float(d_non_prep)
        prep_drop_explains = (
            pol.allow_non_prep_arithmetic_advisory
            and d_prep is not None
            and float(d_prep) <= -pol.max_prep_delta_ms
            and d_cpu is not None
            and float(d_cpu) <= pol.max_cpu_busy_delta_ms
            and abs(float(d_prep)) > max(0.0, float(d_cpu))
            and (non_prep_val + float(d_prep)) <= pol.max_cpu_busy_delta_ms
            and not fps_regressed
            and not gpu_regressed
        )
        if prep_drop_explains:
            extra_warnings.append({
                "code": "NON_PREP_ARITHMETIC_SHIFT",
                "severity": "info",
                "detail": (
                    f"non_prep_cpu {non_prep_val:+.2f}ms is arithmetic shift from faster prep_3d_med "
                    f"({float(d_prep):+.2f}ms) with non-regressing CPUBusy ({float(d_cpu):+.2f}ms), "
                    f"GPUBusy ({d_gpu if d_gpu is not None else 'n/a'}ms), and FPS"
                ),
            })
        else:
            reasons.append(f"non_prep_cpu_delta={non_prep_val:+.2f}ms > {pol.max_non_prep_cpu_delta_ms:+.2f}ms")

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
    if p.is_file():
        seal_dir = p.parent
        seal_file = p
    elif (p / "larp-seal.json").is_file():
        seal_dir = p
        seal_file = p / "larp-seal.json"
    else:
        return None
    chk = seal.check_seal(seal_file)
    exec_sha = chk["checks"].get("executable_sha256")
    if not exec_sha:
        try:
            exec_sha = json.loads(seal_file.read_text(encoding="utf-8")).get("executable_sha256")
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "seal_dir": str(seal_dir),
        "seal_file": str(seal_file),
        "ok": chk["ok"],
        "tag": chk["checks"].get("tag"),
        "commit_sha": chk["checks"].get("commit_sha"),
        "executable_sha256": exec_sha,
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


def _reason_key(reason: str) -> str:
    return reason.split("=", 1)[0].strip()


def _detect_modal_shift(
    side_a: dict[str, Any],
    side_b: dict[str, Any],
    play_a: dict[str, Any],
    play_b: dict[str, Any],
) -> dict[str, Any]:
    """Detect scheduling/queue attractor shifts (`fps`, `submissions_inflight_max`, `gpu_wait`)."""
    a_fps = side_a.get("fps_mean")
    b_fps = side_b.get("fps_mean")
    fps_spread_pct: float | None = None
    if a_fps and b_fps and max(float(a_fps), float(b_fps)) > 0:
        fps_spread_pct = round(100.0 * abs(float(b_fps) - float(a_fps)) / max(float(a_fps), float(b_fps)), 2)

    am, bm = (play_a.get("memory") or {}), (play_b.get("memory") or {})
    af, bf = (play_a.get("frame_3d") or {}), (play_b.get("frame_3d") or {})
    inf_a = am.get("submissions_inflight_max")
    inf_b = bm.get("submissions_inflight_max")
    inf_shift = False
    if inf_a is not None and inf_b is not None:
        ia, ib = int(inf_a), int(inf_b)
        hi, lo = max(ia, ib), min(ia, ib)
        inf_shift = (hi - lo) >= 3 and (hi / max(1, lo)) >= 1.5

    gw_a = af.get("gpu_wait_3d_med_ms")
    gw_b = bf.get("gpu_wait_3d_med_ms")
    gwait_delta_ms = round(float(gw_b) - float(gw_a), 2) if (gw_a is not None and gw_b is not None) else None

    shifted = bool(
        (fps_spread_pct is not None and fps_spread_pct >= 10.0)
        or inf_shift
        or (gwait_delta_ms is not None and abs(gwait_delta_ms) >= 3.0)
    )
    return {
        "shifted": shifted,
        "fps_spread_pct": fps_spread_pct,
        "inflight_a": inf_a,
        "inflight_b": inf_b,
        "inflight_shift": inf_shift,
        "gpu_wait_a_ms": gw_a,
        "gpu_wait_b_ms": gw_b,
        "gpu_wait_delta_ms": gwait_delta_ms,
    }


def _bracket_zero_overlap_pair(a1_val: float | None, a2_val: float | None, head_val: float | None, *, digits: int = 2) -> dict[str, Any]:
    if a1_val is None or a2_val is None or head_val is None:
        return {"present": False, "zero_overlap": False}
    lo_ctrl = min(float(a1_val), float(a2_val))
    hi_ctrl = max(float(a1_val), float(a2_val))
    hv = float(head_val)
    d_vs_hi = round(hv - hi_ctrl, digits)
    d_vs_lo = round(hv - lo_ctrl, digits)
    return {
        "present": True,
        "ctrl_min": round(lo_ctrl, digits),
        "ctrl_max": round(hi_ctrl, digits),
        "head": round(hv, digits),
        "zero_overlap_higher": hv > hi_ctrl,
        "zero_overlap_lower": hv < lo_ctrl,
        "min_excess_above_ctrl": d_vs_hi,
        "max_delta_vs_ctrl": d_vs_lo,
    }


def _evaluate_aba_bracket(
    comp_a1_b: dict[str, Any],
    comp_a2_b: dict[str, Any],
    comp_a1_a2: dict[str, Any],
    *,
    v1: dict[str, Any],
    v2: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Combine `A1 -> B` and `A2 -> B` verdicts with bimodal control drift detection."""
    pl12 = comp_a1_a2.get("play_log") or {}
    modal = _detect_modal_shift(
        comp_a1_a2.get("base") or {},
        comp_a1_a2.get("head") or {},
        pl12.get("base") or {},
        pl12.get("head") or {},
    )
    bimodal_control = bool(modal["shifted"])

    r1_map = {_reason_key(r): r for r in v1.get("reasons", [])}
    r2_map = {_reason_key(r): r for r in v2.get("reasons", [])}
    common_keys = [k for k in r1_map if k in r2_map]
    unconditional_reasons = [f"{r1_map[k]} [and vs base2: {r2_map[k]}]" for k in common_keys]
    confounded_reasons: list[str] = []
    for k, txt in r1_map.items():
        if k not in r2_map:
            confounded_reasons.append(f"A1_only:{txt}")
    for k, txt in r2_map.items():
        if k not in r1_map:
            confounded_reasons.append(f"A2_only:{txt}")

    pl1 = comp_a1_b.get("play_log") or {}
    pl2 = comp_a2_b.get("play_log") or {}
    prep_z = _bracket_zero_overlap_pair(
        ((pl1.get("base") or {}).get("frame_3d") or {}).get("prep_3d_med_ms"),
        ((pl2.get("base") or {}).get("frame_3d") or {}).get("prep_3d_med_ms"),
        ((pl1.get("head") or {}).get("frame_3d") or {}).get("prep_3d_med_ms"),
        digits=2,
    )
    card_z = _bracket_zero_overlap_pair(
        ((pl1.get("base") or {}).get("memory") or {}).get("card_3d_med_mb"),
        ((pl2.get("base") or {}).get("memory") or {}).get("card_3d_med_mb"),
        ((pl1.get("head") or {}).get("memory") or {}).get("card_3d_med_mb"),
        digits=1,
    )
    gpu_z = _bracket_zero_overlap_pair(
        (comp_a1_b.get("base") or {}).get("gpu_busy_med_ms"),
        (comp_a2_b.get("base") or {}).get("gpu_busy_med_ms"),
        (comp_a1_b.get("head") or {}).get("gpu_busy_med_ms"),
        digits=2,
    )

    warnings: list[dict[str, Any]] = list(v1.get("warnings") or [])
    seen_codes = {w.get("code") for w in warnings}
    for w in v2.get("warnings") or []:
        if w.get("code") not in seen_codes:
            warnings.append(w)
            seen_codes.add(w.get("code"))

    if bimodal_control:
        warnings.append({
            "code": "BIMODAL_CONTROL_REGIME",
            "severity": "warn",
            "detail": (
                f"Control runs A1 vs A2 diverged (fps_spread={modal['fps_spread_pct']}%, "
                f"inflight={modal['inflight_a']}->{modal['inflight_b']}, "
                f"gpu_wait_delta={modal['gpu_wait_delta_ms']}ms); single-control non_prep_cpu deltas may reflect attractor shift."
            ),
        })

    if confounded_reasons:
        warnings.append({
            "code": "ABA_CONFOUNDED_REGIME_METRIC",
            "severity": "warn",
            "detail": "Metrics failing against only one control run: " + "; ".join(confounded_reasons),
        })

    if not comp_a1_b.get("ok") or not comp_a2_b.get("ok"):
        combined = {
            "verdict": "INCONCLUSIVE",
            "hold": True,
            "reasons": ["missing_or_empty_aba_presentmon_frames"],
            "warnings": warnings,
            "policy": v1.get("policy"),
        }
    elif unconditional_reasons:
        combined = {
            "verdict": "HOLD",
            "hold": True,
            "reasons": unconditional_reasons,
            "warnings": warnings,
            "policy": v1.get("policy"),
        }
    elif confounded_reasons:
        combined = {
            "verdict": "INCONCLUSIVE",
            "hold": True,
            "reasons": ["aba_bimodal_control_confounded" if bimodal_control else "aba_single_control_only_regression", *confounded_reasons],
            "warnings": warnings,
            "policy": v1.get("policy"),
        }
    else:
        combined = {
            "verdict": "KEEP",
            "hold": False,
            "reasons": [],
            "warnings": warnings,
            "policy": v1.get("policy"),
        }

    aba_meta = {
        "enabled": True,
        "bimodal_control": bimodal_control,
        "control_drift": modal,
        "verdict_vs_base1": v1["verdict"],
        "verdict_vs_base2": v2["verdict"],
        "unconditional_reasons": unconditional_reasons,
        "confounded_reasons": confounded_reasons,
        "bimodal_free_signals": {
            "prep_3d_med_ms": prep_z,
            "card_3d_med_mb": card_z,
            "gpu_busy_med_ms": gpu_z,
        },
        "compare_base2_head": comp_a2_b,
        "compare_base1_base2": comp_a1_a2,
    }
    return combined, aba_meta


def _format_aba_markdown(aba: dict[str, Any], *, a1_label: str, b_label: str, a2_label: str) -> str:
    bf = aba.get("bimodal_free_signals") or {}
    pz = bf.get("prep_3d_med_ms") or {}
    cz = bf.get("card_3d_med_mb") or {}
    gz = bf.get("gpu_busy_med_ms") or {}
    cd = aba.get("control_drift") or {}
    lines = [
        "",
        f"### A-B-A Control Bracket (`{a1_label}` / `{b_label}` / `{a2_label}`)",
        f"- **Verdicts:** vs `{a1_label}` = `{aba.get('verdict_vs_base1')}`, vs `{a2_label}` = `{aba.get('verdict_vs_base2')}`, **Bimodal Control:** `{aba.get('bimodal_control')}`",
        f"- **Control Drift (`{a1_label}` vs `{a2_label}`):** FPS spread `{cd.get('fps_spread_pct')}%`, inflight `{cd.get('inflight_a')} -> {cd.get('inflight_b')}`, GPUWait `{cd.get('gpu_wait_a_ms')} -> {cd.get('gpu_wait_b_ms')} ms`",
    ]
    if pz.get("present"):
        lines.append(f"- **Bimodal-Free `prep_3d_med_ms`:** controls `[{pz['ctrl_min']}, {pz['ctrl_max']}]`, head `{pz['head']}`, min excess `{pz['min_excess_above_ctrl']:+.2f} ms`, zero-overlap `{pz['zero_overlap_higher']}`")
    if cz.get("present"):
        lines.append(f"- **Bimodal-Free `card_3d_med_mb`:** controls `[{cz['ctrl_min']}, {cz['ctrl_max']}]`, head `{cz['head']}`, min excess `{cz['min_excess_above_ctrl']:+.1f} MB`, zero-overlap `{cz['zero_overlap_higher']}`")
    if gz.get("present"):
        lines.append(f"- **Bimodal-Free `gpu_busy_med_ms`:** controls `[{gz['ctrl_min']}, {gz['ctrl_max']}]`, head `{gz['head']}`, min excess `{gz['min_excess_above_ctrl']:+.2f} ms`, zero-overlap `{gz['zero_overlap_higher']}`")
    if aba.get("unconditional_reasons"):
        lines.append("- **Unconditional Regressions:** " + "; ".join(aba["unconditional_reasons"]))
    if aba.get("confounded_reasons"):
        lines.append("- **Single-Control-Only / Regime-Confounded:** " + "; ".join(aba["confounded_reasons"]))
    return "\n".join(lines) + "\n"


def run_ab_compare(
    base_ref: str | Path,
    head_ref: str | Path,
    *,
    base2_ref: str | Path | None = None,
    aba_interleave: bool = False,
    base_seal: str | Path | None = None,
    head_seal: str | Path | None = None,
    commit_range: str | None = None,
    runner_cmd: str | None = None,
    out_dir: str | Path | None = None,
    adapter: str | None = None,
    worker: str | None = None,
    from_s: float = 0.0,
    to_s: float | None = None,
    auto_3d: bool = False,
    stale_control_hours: float = 2.0,
    policy: VerdictPolicy | None = None,
    runner_fn: Callable[..., Path] | None = None,
) -> dict[str, Any]:
    """Compare a baseline vs candidate run (plus optional A-B-A second control `base2_ref`) and emit a verdict."""
    b_path = Path(base_ref)
    h_path = Path(head_ref)
    b2_path = Path(base2_ref) if base2_ref else None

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
        if b2_path is None and aba_interleave:
            b2_path = invoker(
                runner_cmd or "",
                label="base2",
                commit=str(base_ref),
                seal_dir=Path(base_seal) if base_seal else None,
                out_dir=work_root / "base2",
                adapter=adapter,
                worker=worker,
            )
        elif b2_path is not None and not b2_path.exists():
            b2_path = invoker(
                runner_cmd or "",
                label="base2",
                commit=str(base2_ref),
                seal_dir=Path(base_seal) if base_seal else None,
                out_dir=work_root / "base2",
                adapter=adapter,
                worker=worker,
            )

    comp = presentmon.compare_runs(
        b_path,
        h_path,
        from_s=from_s,
        to_s=to_s,
        auto_3d=auto_3d,
        stale_control_hours=stale_control_hours,
    )
    h_triage = triage.triage_run(h_path) if h_path.is_dir() else None
    pose_ok = _load_batch_pose_ok(h_path) if h_path.is_dir() else None
    verdict = evaluate_ab_verdict(comp, policy=policy, head_triage=h_triage, pose_matched=pose_ok)
    md = presentmon.format_compare_markdown(comp, base_label=b_path.name, head_label=h_path.name)

    aba_meta: dict[str, Any] | None = None
    if b2_path is not None:
        comp_a2 = presentmon.compare_runs(
            b2_path,
            h_path,
            from_s=from_s,
            to_s=to_s,
            auto_3d=auto_3d,
            stale_control_hours=stale_control_hours,
        )
        comp_aa = presentmon.compare_runs(
            b_path,
            b2_path,
            from_s=from_s,
            to_s=to_s,
            auto_3d=auto_3d,
            stale_control_hours=stale_control_hours,
        )
        v2 = evaluate_ab_verdict(comp_a2, policy=policy, head_triage=h_triage, pose_matched=pose_ok)
        verdict, aba_meta = _evaluate_aba_bracket(comp, comp_a2, comp_aa, v1=verdict, v2=v2)
        md += _format_aba_markdown(aba_meta, a1_label=b_path.name, b_label=h_path.name, a2_label=b2_path.name)
    else:
        pl_single = comp.get("play_log") or {}
        modal_single = _detect_modal_shift(
            comp.get("base") or {},
            comp.get("head") or {},
            pl_single.get("base") or {},
            pl_single.get("head") or {},
        )
        if modal_single["inflight_shift"] and modal_single["gpu_wait_delta_ms"] is not None and abs(modal_single["gpu_wait_delta_ms"]) >= 3.0:
            verdict.setdefault("warnings", []).append({
                "code": "MODAL_REGIME_SHIFT_SUSPECT",
                "severity": "info",
                "detail": (
                    f"inflight={modal_single['inflight_a']}->{modal_single['inflight_b']} and "
                    f"gpu_wait_delta={modal_single['gpu_wait_delta_ms']:+.2f}ms; run with --base2 / --aba-interleave to confirm against A-B-A control bracket."
                ),
            })

    b_seal_meta = _resolve_seal_meta(base_seal)
    h_seal_meta = _resolve_seal_meta(head_seal)
    payload: dict[str, Any] = {
        "ok": comp["ok"] and (b2_path is None or bool((aba_meta or {}).get("compare_base2_head", {}).get("ok"))),
        "schema": 1,
        "timestamp_utc": _utc_now(),
        "base_ref": str(base_ref),
        "head_ref": str(head_ref),
        "base2_ref": str(b2_path) if b2_path is not None else None,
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
        "aba": aba_meta,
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
    auto_3d: bool = False,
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
            auto_3d=auto_3d,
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
