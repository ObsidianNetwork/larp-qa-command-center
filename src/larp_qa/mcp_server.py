"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for `larp-qa-command-center` (12 generic tools)."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import sys
from typing import Any

from larp_qa import (
    __version__,
    bisect,
    copilot,
    pass_viewer,
    pr_watch,
    presentmon,
    scrub,
    seal,
    triage,
    visual_diff,
    visual_gate,
    voice_lint,
    workers,
)

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "larp_qa_health",
        "description": "Report larp-qa version, optional visual dependencies, and configured worker/adapter profiles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workers_file": {"type": "string", "description": "Optional path to workers.json"},
            },
        },
    },
    {
        "name": "larp_qa_seal_check",
        "description": "Validate larp-seal.json, executable SHA-256, shader-replace count, and mimalloc policy.",
        "inputSchema": {
            "type": "object",
            "required": ["seal_dir"],
            "properties": {
                "seal_dir": {"type": "string"},
                "mimalloc_policy": {"type": "string", "enum": ["forbid", "allow", "require"]},
            },
        },
    },
    {
        "name": "larp_qa_scrub_check",
        "description": "Scan a directory tree for forbidden binaries, secrets, private paths, or title artifacts.",
        "inputSchema": {
            "type": "object",
            "required": ["root"],
            "properties": {"root": {"type": "string"}},
        },
    },
    {
        "name": "larp_qa_triage_run",
        "description": "Triage a run directory (crashes, DRED ops, telemetry.jsonl, and play.log memory/preparing stats).",
        "inputSchema": {
            "type": "object",
            "required": ["run_dir"],
            "properties": {"run_dir": {"type": "string"}},
        },
    },
    {
        "name": "larp_qa_compare_runs",
        "description": "Compare baseline vs head PresentMon CSVs/4-scene batches + play.log non_prep_cpu/memory + HOLD/KEEP verdict.",
        "inputSchema": {
            "type": "object",
            "required": ["base_path", "head_path"],
            "properties": {
                "base_path": {"type": "string"},
                "head_path": {"type": "string"},
                "from_s": {"type": "number"},
                "to_s": {"type": "number"},
                "auto_3d": {"type": "boolean"},
                "include_markdown": {"type": "boolean"},
            },
        },
    },
    {
        "name": "larp_qa_bisect",
        "description": "Run an isolated A/B verdict or binary-search bisect across ordered commits/run dirs.",
        "inputSchema": {
            "type": "object",
            "required": ["baseline_run"],
            "properties": {
                "baseline_run": {"type": "string"},
                "base2_ref": {"type": "string"},
                "aba_interleave": {"type": "boolean"},
                "commits": {"type": "array", "items": {"type": "string"}},
                "runs_map": {"type": "object"},
                "builds_dir": {"type": "string"},
                "runner_cmd": {"type": "string"},
                "out_dir": {"type": "string"},
                "adapter": {"type": "string"},
                "worker": {"type": "string"},
                "from_s": {"type": "number"},
                "to_s": {"type": "number"},
                "auto_3d": {"type": "boolean"},
            },
        },
    },
    {
        "name": "larp_qa_visual_gate",
        "description": "Score captured PNG screenshots for shadow blocks (A), banding (B), and white speckles (C).",
        "inputSchema": {
            "type": "object",
            "required": ["run_dir"],
            "properties": {
                "run_dir": {"type": "string"},
                "max_images": {"type": "integer"},
            },
        },
    },
    {
        "name": "larp_qa_visual_diff",
        "description": "Generate 4x nearest-neighbor visual diff crop + SSIM/PSNR metrics, or package clean-room PR evidence outside git.",
        "inputSchema": {
            "type": "object",
            "required": ["base_path", "head_path", "out_path"],
            "properties": {
                "action": {"type": "string", "enum": ["crop", "pr_package"]},
                "base_path": {"type": "string"},
                "head_path": {"type": "string"},
                "out_path": {"type": "string"},
                "zoom": {"type": "integer"},
                "stretch": {"type": "number"},
                "crop_size": {"type": "integer"},
                "title": {"type": "string"},
            },
        },
    },
    {
        "name": "larp_qa_inspect_passes",
        "description": "List pass_manifest.json / PRB1 / capture buffers for a run and optionally decode one preview PNG.",
        "inputSchema": {
            "type": "object",
            "required": ["run_dir"],
            "properties": {
                "run_dir": {"type": "string"},
                "decode_file": {"type": "string"},
                "mode": {"type": "string", "enum": ["raw", "tonemap", "heatmap", "depth", "mv", "r11g11b10"]},
                "stretch": {"type": "number"},
            },
        },
    },
    {
        "name": "larp_qa_pr_watch",
        "description": "Check tracked GitHub repo PRs/issues via gh CLI for review requests or external replies, or read cached state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "pr": {"type": "integer", "description": "Optional single PR number to inspect without overwriting cached full-repo state"},
                "cached_only": {"type": "boolean"},
                "state_path": {"type": "string"},
            },
        },
    },
    {
        "name": "larp_qa_copilot_control",
        "description": "Read BenchCtrlV2 pose/waypoints/fixtures or write allowlisted live_ctrl.ini / bench_mod.ini / passes_now / warp.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["read_pose", "list_waypoints", "save_waypoint", "warp_waypoint", "write_live_ctrl", "write_bench_mod", "passes_now", "fixture_list"],
                },
                "copilot_dir": {"type": "string"},
                "data_dir": {"type": "string"},
                "fixtures_dir": {"type": "string"},
                "name": {"type": "string"},
                "settings": {"type": "object"},
                "teleport": {"type": "array", "items": {"type": "number"}},
                "cam_pos": {"type": "array", "items": {"type": "number"}},
                "yaw_deg": {"type": "number"},
                "pitch_deg": {"type": "number"},
                "time_of_day": {"type": "string"},
                "freeze_time": {"type": "boolean"},
                "weather": {"type": "string"},
            },
        },
    },
    {
        "name": "larp_qa_copy_lint",
        "description": "Check PR, release, or chat copy for AI slop, buzzwords, and optional schema_version=1 voice_rules.json profiles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "path": {"type": "string"},
                "profile": {"type": "string"},
                "rules_path": {"type": "string"},
            },
        },
    },
]


def _configure_stdio() -> None:
    if sys.platform != "win32":
        return
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            if hasattr(stream, "buffer"):
                setattr(sys, name, io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace"))


def dispatch_tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute one `larp-qa` MCP tool call and return a JSON-serializable dict."""
    a = args or {}
    if name == "larp_qa_health":
        return {
            "ok": True,
            "version": __version__,
            "tool_count": len(TOOLS),
            "deps": {
                "PIL": importlib.util.find_spec("PIL") is not None,
                "numpy": importlib.util.find_spec("numpy") is not None,
            },
            "workers": workers.load_workers(a.get("workers_file")),
        }
    if name == "larp_qa_seal_check":
        return seal.check_seal(a["seal_dir"], mimalloc_policy=a.get("mimalloc_policy"))
    if name == "larp_qa_scrub_check":
        return scrub.scrub_tree(a["root"])
    if name == "larp_qa_triage_run":
        return triage.triage_run(a["run_dir"])
    if name == "larp_qa_compare_runs":
        comp = presentmon.compare_runs(
            a["base_path"],
            a["head_path"],
            from_s=float(a.get("from_s") or 0.0),
            to_s=float(a["to_s"]) if a.get("to_s") is not None else None,
            auto_3d=bool(a.get("auto_3d", False)),
        )
        verdict = bisect.evaluate_ab_verdict(comp)
        out: dict[str, Any] = {"ok": comp["ok"], "verdict": verdict, "compare": comp}
        if a.get("include_markdown", True):
            out["markdown"] = presentmon.format_compare_markdown(
                comp,
                base_label=Path(a["base_path"]).name,
                head_label=Path(a["head_path"]).name,
            )
        return out
    if name == "larp_qa_bisect":
        from_s = float(a.get("from_s") or 0.0)
        to_s = float(a["to_s"]) if a.get("to_s") is not None else None
        auto_3d = bool(a.get("auto_3d", False))
        commits = a.get("commits")
        if commits:
            return bisect.bisect_builds(
                list(commits),
                baseline_run=a["baseline_run"],
                runs_map=a.get("runs_map"),
                builds_dir=a.get("builds_dir"),
                runner_cmd=a.get("runner_cmd"),
                out_dir=a.get("out_dir"),
                adapter=a.get("adapter"),
                worker=a.get("worker"),
                from_s=from_s,
                to_s=to_s,
                auto_3d=auto_3d,
            )
        head_ref = a.get("head_ref") or next(iter((a.get("runs_map") or {}).values()), "")
        return bisect.run_ab_compare(
            a["baseline_run"],
            head_ref,
            base2_ref=a.get("base2_ref"),
            aba_interleave=bool(a.get("aba_interleave", False)),
            runner_cmd=a.get("runner_cmd"),
            out_dir=a.get("out_dir"),
            adapter=a.get("adapter"),
            worker=a.get("worker"),
            from_s=from_s,
            to_s=to_s,
            auto_3d=auto_3d,
        )
    if name == "larp_qa_visual_gate":
        return visual_gate.score_run_artifacts(a["run_dir"], max_images=int(a.get("max_images") or 5))
    if name == "larp_qa_visual_diff":
        act = str(a.get("action") or "crop")
        zoom = int(a.get("zoom") or 4)
        stretch = float(a.get("stretch") or 1.0)
        if act == "pr_package":
            return visual_diff.package_pr_evidence(
                a["base_path"],
                a["head_path"],
                a["out_path"],
                title=str(a.get("title") or "PR Performance & Visual Evidence"),
                zoom=zoom,
                stretch=stretch,
            )
        return visual_diff.render_zoomed_diff_crop(
            a["base_path"],
            a["head_path"],
            a["out_path"],
            crop_size=int(a.get("crop_size") or 96),
            zoom=zoom,
            stretch=stretch,
        )
    if name == "larp_qa_inspect_passes":
        rdir = Path(a["run_dir"])
        res = pass_viewer.list_run_passes(rdir)
        dec_f = a.get("decode_file")
        if dec_f:
            img_path = (rdir / dec_f).resolve()
            if not img_path.is_relative_to(rdir.resolve()):
                raise ValueError("decode_file escapes run_dir")
            png = pass_viewer.decode_buffer_to_png(
                img_path,
                cache_dir=rdir / ".qa_previews",
                mode=str(a.get("mode") or "raw"),
                stretch=float(a.get("stretch") or 1.0),
            )
            res["decoded_preview_png"] = str(png)
        return res
    if name == "larp_qa_pr_watch":
        if a.get("cached_only"):
            return pr_watch.load_cached_pr_watch(a.get("state_path"))
        raw_pr = a.get("pr")
        items = None
        save_state = True
        if raw_pr is not None:
            if isinstance(raw_pr, bool) or int(raw_pr) <= 0:
                raise ValueError("pr must be a positive integer")
            items = [{"kind": "pr", "number": int(raw_pr)}]
            save_state = False
        return pr_watch.check_pr_watch(
            repo=str(a.get("repo") or "larpcity/larp"),
            items=items,
            state_path=a.get("state_path"),
            save_state=save_state,
        )
    if name == "larp_qa_copilot_control":
        act = str(a["action"])
        if act == "read_pose":
            return copilot.read_bench_pose()
        if act == "list_waypoints":
            return copilot.waypoint_list(a["copilot_dir"])
        if act == "save_waypoint":
            return copilot.waypoint_save(
                a["name"],
                a["copilot_dir"],
                cam_pos=a.get("cam_pos"),
                yaw_deg=float(a.get("yaw_deg") or 0.0),
                pitch_deg=float(a.get("pitch_deg") or 0.0),
                time_of_day=a.get("time_of_day"),
            )
        if act == "warp_waypoint":
            return copilot.warp_to_waypoint(
                a["name"],
                a["copilot_dir"],
                a["data_dir"],
                time_of_day=a.get("time_of_day"),
                freeze_time=a.get("freeze_time"),
                weather=a.get("weather"),
            )
        if act == "write_live_ctrl":
            return copilot.write_live_ctrl(a["data_dir"], a["settings"])
        if act == "write_bench_mod":
            return copilot.write_bench_mod_ini(
                a["data_dir"],
                teleport=a.get("teleport"),
                time_of_day=a.get("time_of_day"),
                freeze_time=a.get("freeze_time"),
                weather=a.get("weather"),
            )
        if act == "passes_now":
            return copilot.trigger_passes_now(a["data_dir"])
        if act == "fixture_list":
            return copilot.fixture_list(a["fixtures_dir"])
        raise ValueError(f"unsupported copilot action: {act!r}")
    if name == "larp_qa_copy_lint":
        prof = str(a.get("profile") or "pr_and_dev")
        rp = a.get("rules_path")
        if a.get("text") is not None:
            return voice_lint.lint_text(str(a["text"]), profile=prof, rules_path=rp)
        if a.get("path"):
            return voice_lint.lint_file(a["path"], profile=prof, rules_path=rp)
        raise ValueError("larp_qa_copy_lint requires 'text' or 'path'")
    raise ValueError(f"unknown tool: {name!r}")


def handle_rpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = req.get("method")
    req_id = req.get("id")
    if method == "notifications/initialized" or req_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "larp-qa-command-center", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        try:
            res = dispatch_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    """Run the blocking line-delimited JSON-RPC 2.0 MCP server on stdin/stdout."""
    _configure_stdio()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        else:
            resp = handle_rpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
