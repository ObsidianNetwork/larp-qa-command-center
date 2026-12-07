"""Unified CLI entry point for `larp-qa-command-center`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from larp_qa import copilot, presentmon, scrub, seal, triage, visual_gate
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
    p_b.add_argument("--json", action="store_true")

    p_c = sub.add_parser("compare", help="Compare before vs after PresentMon 2.x CSVs")
    p_c.add_argument("--base", type=Path, required=True)
    p_c.add_argument("--head", type=Path, required=True)
    p_c.add_argument("--from-s", type=float, default=0.0)
    p_c.add_argument("--to-s", type=float, default=None)
    p_c.add_argument("--markdown", action="store_true")
    p_c.add_argument("--json", action="store_true")

    p_v = sub.add_parser("visual-gate", help="Score captured PNGs for Artifacts (A)/(B)/(C)")
    p_v.add_argument("run_dir", type=Path)
    p_v.add_argument("--max-images", type=int, default=5)
    p_v.add_argument("--json", action="store_true")

    p_t = sub.add_parser("triage", help="Triage play.log DRED breadcrumbs, crashes, and telemetry.jsonl")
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

    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "bench":
        res = presentmon.summarize_rows(presentmon.load_presentmon_csv(args.path), from_s=args.from_s, to_s=args.to_s)
        _emit(res, as_json=args.json, summary=f"frames={res['frames']} fps={res['fps_mean']} p99={res['ft_p99_ms']}ms p999={res['ft_p999_ms']}ms max={res['ft_max_ms']}ms")
        return 0 if res["frames"] > 0 else 1
    if args.cmd == "compare":
        res = presentmon.compare_runs(args.base, args.head, from_s=args.from_s, to_s=args.to_s)
        if args.markdown:
            print(presentmon.format_compare_markdown(res, base_label=args.base.name, head_label=args.head.name), end="")
        else:
            _emit(res, as_json=args.json, summary=f"fps_delta={res['delta']['fps_mean']} p99_delta={res['delta']['ft_p99_ms']}ms")
        return 0 if res["ok"] else 1
    if args.cmd == "visual-gate":
        res = visual_gate.score_run_artifacts(args.run_dir, max_images=args.max_images)
        _emit(res, as_json=args.json, summary=f"scored={res['scored_count']} skipped_dark={res['skipped_dark_frames']} strict_blocks={res.get('max_strict_black_tiles', 0)}")
        return 0 if res["present"] else 1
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
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
