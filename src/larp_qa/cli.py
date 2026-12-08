"""Unified CLI entry point for `larp-qa-command-center`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from larp_qa import (
    bisect,
    copilot,
    mcp_server,
    ops_summary,
    pr_watch,
    presentmon,
    scrub,
    seal,
    triage,
    visual_diff,
    visual_gate,
    visual_sidecar,
    voice_lint,
)
from larp_qa.dashboard import server as dash_server


def _emit(payload: dict[str, Any], *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(summary)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="larp-qa", description="Title-agnostic QA CLI & localhost dashboard for larpcity/larp")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("bench", help="Summarize PresentMon 2.x CSV frame pacing")
    p_b.add_argument("path", type=Path)
    p_b.add_argument("--from-s", type=float, default=0.0)
    p_b.add_argument("--to-s", type=float, default=None)
    p_b.add_argument("--auto-3d", action="store_true", help="Automatically trim pre-3D/menu warmup phase")
    p_b.add_argument("--json", action="store_true")

    p_c = sub.add_parser("compare", help="Compare before vs after PresentMon 2.x CSVs/batches + play.log")
    p_c.add_argument("--base", type=Path, required=True)
    p_c.add_argument("--head", type=Path, required=True)
    p_c.add_argument("--from-s", type=float, default=0.0)
    p_c.add_argument("--to-s", type=float, default=None)
    p_c.add_argument("--auto-3d", action="store_true", help="Automatically trim pre-3D/menu warmup phase")
    p_c.add_argument("--stale-hours", type=float, default=2.0)
    p_c.add_argument("--markdown", action="store_true")
    p_c.add_argument("--json", action="store_true")

    p_ab = sub.add_parser("ab-compare", help="Paired A/B (or A-B-A) verdict across PresentMon + play.log")
    p_ab.add_argument("--base", required=True)
    p_ab.add_argument("--head", required=True)
    p_ab.add_argument("--base2", default=None, help="Optional closing control A2 for an A-B-A bracket")
    p_ab.add_argument("--aba-interleave", action="store_true", help="Re-run base after head via --runner for A-B-A bracketing")
    p_ab.add_argument("--base-seal", type=Path, default=None)
    p_ab.add_argument("--head-seal", type=Path, default=None)
    p_ab.add_argument("--commit-range", default=None)
    p_ab.add_argument("--runner", default=None)
    p_ab.add_argument("--out-dir", type=Path, default=None)
    p_ab.add_argument("--worker", default=None)
    p_ab.add_argument("--adapter", default=None)
    p_ab.add_argument("--from-s", type=float, default=0.0)
    p_ab.add_argument("--to-s", type=float, default=None)
    p_ab.add_argument("--auto-3d", action="store_true", help="Automatically trim pre-3D/menu warmup phase")
    p_ab.add_argument("--stale-hours", type=float, default=2.0)
    p_ab.add_argument("--json", action="store_true")

    p_bi = sub.add_parser("bisect", help="Binary-search ordered builds/commits using A/B verdict gating")
    p_bi.add_argument("--baseline", type=Path, required=True)
    p_bi.add_argument("--commits", required=True, help="Comma-separated ordered [good,...,bad] tags/commits")
    p_bi.add_argument("--runs-map", type=Path, default=None, help="JSON mapping commit -> run_dir")
    p_bi.add_argument("--builds-dir", type=Path, default=None)
    p_bi.add_argument("--runner", default=None)
    p_bi.add_argument("--out-dir", type=Path, default=None)
    p_bi.add_argument("--worker", default=None)
    p_bi.add_argument("--adapter", default=None)
    p_bi.add_argument("--from-s", type=float, default=0.0)
    p_bi.add_argument("--to-s", type=float, default=None)
    p_bi.add_argument("--auto-3d", action="store_true", help="Automatically trim pre-3D/menu warmup phase")
    p_bi.add_argument("--stale-hours", type=float, default=2.0)
    p_bi.add_argument("--interleaved", action="store_true")
    p_bi.add_argument("--json", action="store_true")

    p_v = sub.add_parser("visual-gate", help="Score captured PNGs for Artifacts (A)/(B)/(C)")
    p_v.add_argument("run_dir", type=Path)
    p_v.add_argument("--max-images", type=int, default=5)
    p_v.add_argument("--json", action="store_true")

    p_vd = sub.add_parser("visual-diff", help="Generate 4x NN zoomed diff crop + SSIM/PSNR metrics")
    p_vd.add_argument("--base", type=Path, required=True)
    p_vd.add_argument("--head", type=Path, required=True)
    p_vd.add_argument("--out", type=Path, required=True)
    p_vd.add_argument("--zoom", type=int, default=4)
    p_vd.add_argument("--stretch", type=float, default=1.0)
    p_vd.add_argument("--crop-size", type=int, default=96)
    p_vd.add_argument("--roi", default=None, help="Optional x,y,w,h")
    p_vd.add_argument("--json", action="store_true")

    p_pp = sub.add_parser("pr-package", help="Generate clean-room PR_EVIDENCE.md + 4x NN crops outside git")
    p_pp.add_argument("--base", type=Path, required=True)
    p_pp.add_argument("--head", type=Path, required=True)
    p_pp.add_argument("--out-dir", type=Path, required=True)
    p_pp.add_argument("--title", default="PR Performance & Visual Evidence")
    p_pp.add_argument("--zoom", type=int, default=4)
    p_pp.add_argument("--stretch", type=float, default=1.0)
    p_pp.add_argument("--max-pairs", type=int, default=3)
    p_pp.add_argument("--json", action="store_true")

    p_pw = sub.add_parser("pr-watch", help="Check upstream repo PRs/issues for review requests & replies")
    p_pw.add_argument("--repo", default="larpcity/larp")
    p_pw.add_argument("--state-path", type=Path, default=None)
    p_pw.add_argument("--cached", action="store_true")
    p_pw.add_argument("--json", action="store_true")

    p_t = sub.add_parser("triage", help="Triage play.log DRED breadcrumbs, crashes, memory, and telemetry.jsonl")
    p_t.add_argument("run_dir", type=Path)
    p_t.add_argument("--json", action="store_true")

    p_s = sub.add_parser("seal-check", help="Validate larp-seal.json, SHA-256, and mimalloc policy")
    p_s.add_argument("seal_dir", type=Path)
    p_s.add_argument("--mimalloc-policy", choices=seal.MIMALLOC_POLICIES, default=None)
    p_s.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("scrub-check", help="Verify tree has 0 forbidden binaries, paths, secrets, or title artifacts")
    p_sc.add_argument("root", type=Path)
    p_sc.add_argument("--json", action="store_true")

    p_cc = sub.add_parser("copilot-capture", help="Non-intrusive PresentMon + PrintWindow PNG capture on running larp.exe")
    p_cc.add_argument("--scene", required=True)
    p_cc.add_argument("--seconds", type=float, default=15.0)
    p_cc.add_argument("--frames", type=int, default=5)
    p_cc.add_argument("--out-dir", type=Path, required=True)
    p_cc.add_argument("--pid", type=int, default=None)
    p_cc.add_argument("--log-path", type=Path, default=None)
    p_cc.add_argument("--telemetry-path", type=Path, default=None)
    p_cc.add_argument("--stretch", type=int, choices=(1, 5, 10), default=1)
    p_cc.add_argument("--beep", action="store_true")
    p_cc.add_argument("--json", action="store_true")

    p_fs = sub.add_parser("fixture-snapshot", help="Read-only save-slot fixture snapshot with SHA-256 manifest")
    p_fs.add_argument("--name", required=True)
    p_fs.add_argument("--data-dir", type=Path, required=True)
    p_fs.add_argument("--fixtures-root", type=Path, required=True)
    p_fs.add_argument("--commit-sha", default=None)
    p_fs.add_argument("--json", action="store_true")

    p_fl = sub.add_parser("fixture-list", help="List saved fixtures and verify SHA-256 manifest integrity")
    p_fl.add_argument("--fixtures-root", type=Path, required=True)
    p_fl.add_argument("--json", action="store_true")

    p_d = sub.add_parser("dashboard", help="Run localhost (127.0.0.1) 5-tab QA dashboard")
    p_d.add_argument("--builds-dir", type=Path, required=True)
    p_d.add_argument("--runs-dir", type=Path, default=None)
    p_d.add_argument("--fixtures-dir", type=Path, default=None)
    p_d.add_argument("--copilot-dir", type=Path, default=None)
    p_d.add_argument("--port", type=int, default=8765)

    p_op = sub.add_parser("ops-summary", help="Summarize a large frame-*-ops.txt capture into compact <200 KB JSON")
    p_op.add_argument("ops_path", type=Path)
    p_op.add_argument("--out", type=Path, default=None)
    p_op.add_argument("--max-bytes", type=int, default=200_000)
    p_op.add_argument("--json", action="store_true")

    p_cl = sub.add_parser("copy-lint", help="Lint PR/release/Discord copy for AI slop and voice-profile compliance")
    p_cl.add_argument("path", nargs="?", type=Path, default=None, help="Text or Markdown file to lint")
    p_cl.add_argument("--text", default=None, help="Inline text to lint instead of a file")
    p_cl.add_argument("--profile", default="pr_and_dev", help="Profile name (e.g. pr_and_dev, discord_player)")
    p_cl.add_argument("--rules", type=Path, default=None, help="Optional schema_version=1 voice_rules.json")
    p_cl.add_argument("--json", action="store_true")

    p_vs = sub.add_parser("visual-sidecar", help="Cross-platform zero-D3D12-hook Visual QA sidecar (live overlay or silent A-B-A)")
    p_vs.add_argument("--mode", choices=("auto", "live", "aba"), default="auto")
    p_vs.add_argument("--hotkey", default=None)
    p_vs.add_argument("--waypoint-hotkey", default=None, help="1-click Save Waypoint hotkey (default Ctrl+Shift+F8)")
    p_vs.add_argument("--copilot-root", type=Path, default=None, help="Root dir holding waypoints/ (default parent of --inbox-dir)")
    p_vs.add_argument("--shimmer-frames", type=int, default=0, help="If >=2, capture 12-16 frame static shimmer burst on --oneshot")
    p_vs.add_argument("--save-waypoint", default=None, help="Save one live waypoint immediately and exit")
    p_vs.add_argument("--pid", type=int, default=None)
    p_vs.add_argument("--window-title", default=None)
    p_vs.add_argument("--build-tag", default=None)
    p_vs.add_argument("--commit-sha", default=None)
    p_vs.add_argument("--scene", default=None)
    p_vs.add_argument("--frame", type=int, default=None)
    p_vs.add_argument("--fps", type=float, default=None)
    p_vs.add_argument("--vram-mb", type=float, default=None)
    p_vs.add_argument("--aba-phase", default=None)
    p_vs.add_argument("--log-path", type=Path, default=None)
    p_vs.add_argument("--telemetry-path", type=Path, default=None)
    p_vs.add_argument("--run-dir", type=Path, default=None)
    p_vs.add_argument("--inbox-dir", type=Path, default=Path("qa-data/copilot/visual_inbox"))
    p_vs.add_argument("--dashboard-url", default=None)
    p_vs.add_argument("--webhook-url", default=None)
    p_vs.add_argument("--tags", default="")
    p_vs.add_argument("--no-overlay", action="store_true")
    p_vs.add_argument("--oneshot", action="store_true")
    p_vs.add_argument("--json", action="store_true")

    p_sb = sub.add_parser("shimmer-burst", help="Capture/score 12-16 consecutive static-pose frames for Artifact (D) temporal shimmer")
    p_sb.add_argument("target_dir", type=Path, help="Run/shimmer directory (or output directory with --capture)")
    p_sb.add_argument("--frames", type=int, default=14)
    p_sb.add_argument("--interval-ms", type=float, default=40.0)
    p_sb.add_argument("--capture", action="store_true", help="Capture live burst from running window before scoring")
    p_sb.add_argument("--scene", default="shimmer-burst")
    p_sb.add_argument("--out-heatmap", type=Path, default=None)
    p_sb.add_argument("--json", action="store_true")

    p_t1 = sub.add_parser("tier1-bench", help="Tier-1 fast locked micro-A-B-A regression gate (+ shimmer burst)")
    p_t1.add_argument("--base", required=True)
    p_t1.add_argument("--head", required=True)
    p_t1.add_argument("--base2", default=None)
    p_t1.add_argument("--shimmer-dir", type=Path, default=None)
    p_t1.add_argument("--from-s", type=float, default=0.0)
    p_t1.add_argument("--to-s", type=float, default=None)
    p_t1.add_argument("--auto-3d", action="store_true")
    p_t1.add_argument("--json", action="store_true")

    p_t2 = sub.add_parser("tier2-suite", help="Tier-2 Multi-Waypoint Visual & Streaming Torture Suite (4-6 waypoints + 20-30s settle)")
    p_t2.add_argument("--suite-name", required=True)
    p_t2.add_argument("--waypoints", required=True, help="Comma-separated 4-6 saved waypoint names")
    p_t2.add_argument("--data-dir", type=Path, required=True)
    p_t2.add_argument("--copilot-dir", type=Path, required=True)
    p_t2.add_argument("--settle-s", type=float, default=24.0)
    p_t2.add_argument("--capture-s", type=float, default=15.0)
    p_t2.add_argument("--shimmer-frames", type=int, default=14)
    p_t2.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    p_t2.add_argument("--json", action="store_true")

    p_is = sub.add_parser("input-script", help="Generate unattended LARP_INPUT_SCRIPT with boot press-A and anti-orbit keepalive")
    p_is.add_argument("--out", type=Path, required=True)
    p_is.add_argument("--press-a-times", default="25,35,45,55,65")
    p_is.add_argument("--keepalive-start-s", type=float, default=75.0)
    p_is.add_argument("--keepalive-end-s", type=float, default=480.0)
    p_is.add_argument("--interval-s", type=float, default=6.0)
    p_is.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Run stdlib JSON-RPC 2.0 stdio MCP server (12 tools)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "bench":
        res = presentmon.summarize_run(args.path, from_s=args.from_s, to_s=args.to_s, auto_3d=args.auto_3d)
        _emit(res, as_json=args.json, summary=f"frames={res['frames']} fps={res['fps_mean']} p99={res['ft_p99_ms']}ms p999={res['ft_p999_ms']}ms max={res['ft_max_ms']}ms")
        return 0 if res["frames"] > 0 else 1
    if args.cmd == "compare":
        res = presentmon.compare_runs(
            args.base,
            args.head,
            from_s=args.from_s,
            to_s=args.to_s,
            auto_3d=args.auto_3d,
            stale_control_hours=args.stale_hours,
        )
        if args.markdown:
            print(presentmon.format_compare_markdown(res, base_label=args.base.name, head_label=args.head.name), end="")
        else:
            _emit(res, as_json=args.json, summary=f"fps_delta={res['delta']['fps_mean']} p99_delta={res['delta']['ft_p99_ms']}ms")
        return 0 if res["ok"] else 1
    if args.cmd == "ab-compare":
        res = bisect.run_ab_compare(
            args.base,
            args.head,
            base2_ref=args.base2,
            aba_interleave=args.aba_interleave,
            base_seal=args.base_seal,
            head_seal=args.head_seal,
            commit_range=args.commit_range,
            runner_cmd=args.runner,
            out_dir=args.out_dir,
            adapter=args.adapter,
            worker=args.worker,
            from_s=args.from_s,
            to_s=args.to_s,
            auto_3d=args.auto_3d,
            stale_control_hours=args.stale_hours,
        )
        _emit(res, as_json=args.json, summary=f"verdict={res['verdict']['verdict']} reasons={res['verdict']['reasons']}")
        return 0 if res["ok"] and not res["verdict"]["hold"] else 1
    if args.cmd == "bisect":
        commits = [c.strip() for c in args.commits.split(",") if c.strip()]
        rmap = json.loads(args.runs_map.read_text(encoding="utf-8")) if args.runs_map else None
        res = bisect.bisect_builds(
            commits,
            baseline_run=args.baseline,
            runs_map=rmap,
            builds_dir=args.builds_dir,
            runner_cmd=args.runner,
            out_dir=args.out_dir,
            adapter=args.adapter,
            worker=args.worker,
            from_s=args.from_s,
            to_s=args.to_s,
            auto_3d=args.auto_3d,
            stale_control_hours=args.stale_hours,
            interleaved=args.interleaved,
        )
        _emit(res, as_json=args.json, summary=f"status={res['status']} first_bad={res['first_bad']} last_good={res['last_good']}")
        return 0 if res["ok"] else 1
    if args.cmd == "visual-gate":
        res = visual_gate.score_run_artifacts(args.run_dir, max_images=args.max_images)
        _emit(res, as_json=args.json, summary=f"scored={res['scored_count']} skipped_dark={res['skipped_dark_frames']} strict_blocks={res.get('max_strict_black_tiles', 0)}")
        return 0 if res["present"] else 1
    if args.cmd == "visual-diff":
        roi = tuple(int(x) for x in args.roi.split(",")) if args.roi else None
        res = visual_diff.render_zoomed_diff_crop(
            args.base,
            args.head,
            args.out,
            roi=roi,  # type: ignore[arg-type]
            crop_size=args.crop_size,
            zoom=args.zoom,
            stretch=args.stretch,
        )
        _emit(res, as_json=args.json, summary=f"ssim={res['metrics']['ssim']} psnr={res['metrics']['psnr_db']}dB out={res['out_png']}")
        return 0 if res["ok"] else 1
    if args.cmd == "pr-package":
        res = visual_diff.package_pr_evidence(
            args.base,
            args.head,
            args.out_dir,
            title=args.title,
            zoom=args.zoom,
            stretch=args.stretch,
            max_pairs=args.max_pairs,
        )
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} crops={res['crop_count']} md={res['markdown_path']}")
        return 0 if res["ok"] else 1
    if args.cmd == "pr-watch":
        res = pr_watch.load_cached_pr_watch(args.state_path) if args.cached else pr_watch.check_pr_watch(repo=args.repo, state_path=args.state_path)
        _emit(res, as_json=args.json, summary=f"repo={res.get('repo')} attention={res.get('attention_count', 0)}")
        return 0 if res.get("ok") else 1
    if args.cmd == "triage":
        res = triage.triage_run(args.run_dir)
        _emit(res, as_json=args.json, summary=f"verdict={res['verdict']} crashes={res['crash_count']} fps_med={res['telemetry']['fps_med']}")
        return 0 if res["ok"] else 1
    if args.cmd == "seal-check":
        res = seal.check_seal(args.seal_dir, mimalloc_policy=args.mimalloc_policy)
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} policy={res['checks'].get('mimalloc_policy')} errors={len(res['errors'])}")
        return 0 if res["ok"] else 1
    if args.cmd == "scrub-check":
        res = scrub.scrub_tree(args.root)
        _emit(res, as_json=args.json, summary=f"scrub_ok={res['ok']} files={res['files_scanned']} violations={res['violation_count']}")
        return 0 if res["ok"] else 1
    if args.cmd == "copilot-capture":
        res = copilot.copilot_capture(
            args.scene,
            seconds=args.seconds,
            frames=args.frames,
            out_dir=args.out_dir,
            pid=args.pid,
            log_path=args.log_path,
            telemetry_path=args.telemetry_path,
            stretch=args.stretch,
            beep=args.beep,
        )
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} frames={res.get('frames_captured', 0)}")
        return 0 if res["ok"] else 1
    if args.cmd == "fixture-snapshot":
        res = copilot.fixture_snapshot(
            args.name,
            args.data_dir,
            fixtures_root=args.fixtures_root,
            commit_sha=args.commit_sha,
        )
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} files={res['manifest']['file_count']}")
        return 0 if res["ok"] else 1
    if args.cmd == "fixture-list":
        res = copilot.fixture_list(args.fixtures_root)
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} count={res['count']}")
        return 0 if res["ok"] else 1
    if args.cmd == "dashboard":
        dash_server.serve(
            args.builds_dir,
            runs_dir=args.runs_dir,
            fixtures_dir=args.fixtures_dir,
            copilot_dir=args.copilot_dir,
            port=args.port,
        )
        return 0
    if args.cmd == "ops-summary":
        res = ops_summary.summarize_ops_log(args.ops_path, out_json=args.out, max_bytes=args.max_bytes)
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} draws={res['counts']['draws']} dispatches={res['counts']['dispatches']} bytes={res['summary_bytes']}")
        return 0 if res["ok"] else 1
    if args.cmd == "copy-lint":
        if args.text is not None:
            res = voice_lint.lint_text(args.text, profile=args.profile, rules_path=args.rules)
        elif args.path is not None:
            res = voice_lint.lint_file(args.path, profile=args.profile, rules_path=args.rules)
        else:
            res = voice_lint.lint_text(sys.stdin.read(), profile=args.profile, rules_path=args.rules)
        _emit(res, as_json=args.json, summary=f"ok={res['ok']} profile={res['profile']} issues={res['issue_count']}")
        return 0 if res["ok"] else 1
    if args.cmd == "visual-sidecar":
        runner = visual_sidecar.VisualSidecarRunner(
            mode=args.mode,
            hotkey=args.hotkey,
            waypoint_hotkey=args.waypoint_hotkey,
            pid=args.pid,
            window_title=args.window_title,
            build_tag=args.build_tag,
            commit_sha=args.commit_sha,
            scene=args.scene,
            frame=args.frame,
            fps=args.fps,
            vram_mb=args.vram_mb,
            aba_phase=args.aba_phase,
            log_path=args.log_path,
            telemetry_path=args.telemetry_path,
            run_dir=args.run_dir,
            inbox_dir=args.inbox_dir,
            copilot_root=args.copilot_root,
            dashboard_url=args.dashboard_url,
            webhook_url=args.webhook_url,
            default_tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
            no_overlay=args.no_overlay,
            shimmer_frames=args.shimmer_frames,
        )
        if args.save_waypoint:
            res = runner.save_waypoint_action(args.save_waypoint)
            _emit(res, as_json=args.json, summary=f"waypoint={args.save_waypoint} ok={res.get('ok')}")
            return 0 if res.get("ok") else 1
        if args.oneshot:
            if args.shimmer_frames >= 2:
                res = runner.capture_shimmer_burst(frames=args.shimmer_frames)
            else:
                res = runner.trigger_capture(synchronous=True)
            _emit(res, as_json=args.json, summary=f"mode={res.get('mode')} capture_ms={res.get('capture_ms')}")
            return 0 if res.get("ok") else 1
        results = runner.run_hotkey_loop()
        _emit({"ok": True, "captures": len(results), "results": results}, as_json=args.json, summary=f"captures={len(results)}")
        return 0
    if args.cmd == "shimmer-burst":
        if args.capture:
            res = copilot.capture_shimmer_burst(args.scene, frames=args.frames, interval_ms=args.interval_ms, out_dir=args.target_dir)
        else:
            burst = visual_gate.find_shimmer_burst(args.target_dir)
            hm = args.out_heatmap or (args.target_dir / "shimmer_heatmap.png")
            res = visual_gate.score_shimmer_burst(burst, out_heatmap_png=hm)
        _emit(res, as_json=args.json, summary=f"shimmer_index={res.get('shimmer_index', (res.get('artifact_d_shimmer') or {}).get('shimmer_index'))}")
        return 0 if res.get("ok") else 1
    if args.cmd == "tier1-bench":
        res = copilot.run_tier1_aba_gate(
            args.base,
            args.head,
            base2_ref=args.base2,
            shimmer_dir=args.shimmer_dir,
            from_s=args.from_s,
            to_s=args.to_s,
            auto_3d=args.auto_3d,
        )
        _emit(res, as_json=args.json, summary=f"tier=1 verdict={(res.get('verdict') or {}).get('verdict')}")
        return 0 if res.get("ok") and not (res.get("verdict") or {}).get("hold") else 1
    if args.cmd == "tier2-suite":
        wps = [w.strip() for w in args.waypoints.split(",") if w.strip()]
        res = copilot.run_tier2_waypoint_suite(
            args.suite_name,
            wps,
            args.data_dir,
            args.copilot_dir,
            settle_s=args.settle_s,
            capture_s=args.capture_s,
            shimmer_frames=args.shimmer_frames,
            platform_mode=args.platform,
        )
        _emit(res, as_json=args.json, summary=f"tier=2 waypoints={res.get('waypoint_count')} settled={res.get('all_stream_settled')}")
        return 0 if res.get("ok") else 1
    if args.cmd == "input-script":
        press_a = [float(x.strip()) for x in str(args.press_a_times).split(",") if x.strip()]
        out_p = copilot.generate_anti_orbit_script(
            args.out,
            press_a_times=press_a,
            keepalive_start_s=args.keepalive_start_s,
            keepalive_end_s=args.keepalive_end_s,
            interval_s=args.interval_s,
        )
        line_count = len(out_p.read_text(encoding="utf-8").splitlines())
        res = {
            "ok": True,
            "path": str(out_p),
            "press_a_times": press_a,
            "keepalive_start_s": args.keepalive_start_s,
            "keepalive_end_s": args.keepalive_end_s,
            "interval_s": args.interval_s,
            "line_count": line_count,
        }
        _emit(res, as_json=args.json, summary=f"ok=True lines={line_count} out={out_p}")
        return 0
    if args.cmd == "mcp":
        return mcp_server.serve_stdio()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
