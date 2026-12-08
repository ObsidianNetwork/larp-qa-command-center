"""Clean-room tests for public LARP Visual QA Sidecar, PR-style A/B slider, and Visual Inbox."""
from __future__ import annotations

import base64
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from larp_qa import cli, copilot, mcp_server, scrub, visual_gate, visual_sidecar
from larp_qa.dashboard import server as dash_server


def _png_bytes(w: int = 32, h: int = 24, r: int = 30, g: int = 90, b: int = 160) -> bytes:
    rgba = bytes([r, g, b, 255]) * (w * h)
    return visual_sidecar.encode_rgba_to_png(w, h, rgba)


class TestLarpVisualSidecarAndDashboard(unittest.TestCase):
    def test_mcp_tool_budget_invariant_is_12(self):
        self.assertEqual(len(mcp_server.TOOLS), 12)

    def test_sidecar_live_vs_aba_and_provenance(self):
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            run_dir = tdir / "run_alpha"
            run_dir.mkdir()
            (run_dir / "play.log").write_text("steady 3d frame=150 fps=92.4\n", encoding="utf-8")
            (run_dir / "telemetry.jsonl").write_text(json.dumps({"frame": 150, "fps": 92.4, "vram_mb": 4096}) + "\n", encoding="utf-8")

            raw_fn = lambda: visual_sidecar.RawFrame(width=32, height=24, capture_ms=1.2, backend="win32_printwindow", png_bytes=_png_bytes())

            runner_aba = visual_sidecar.VisualSidecarRunner(
                mode="auto",
                aba_phase="B",
                build_tag="v0.3.9",
                commit_sha="abc12345",
                run_dir=run_dir,
                inbox_dir=tdir / "inbox",
                capture_fn=raw_fn,
            )
            res_aba = runner_aba.trigger_capture(synchronous=True)
            self.assertTrue(res_aba["ok"])
            self.assertEqual(res_aba["mode"], "aba")
            self.assertTrue(res_aba["item"]["silent"])
            self.assertEqual(res_aba["item"]["provenance"]["frame"], 150)

            runner_live = visual_sidecar.VisualSidecarRunner(
                mode="live",
                build_tag="v0.3.9",
                commit_sha="abc12345",
                run_dir=run_dir,
                inbox_dir=tdir / "inbox",
                capture_fn=raw_fn,
                overlay_fn=lambda _rf, _p: {"tags": ["banding"], "note": "Sky gradient step"},
            )
            res_live = runner_live.trigger_capture(synchronous=True)
            self.assertTrue(res_live["ok"])
            self.assertEqual(res_live["mode"], "live")
            self.assertEqual(res_live["item"]["note"], "Sky gradient step")
            self.assertEqual(res_live["item"]["tags"], ["banding"])

    def test_dashboard_raw_diff_and_visual_inbox_routes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            b_dir = root / "runs" / "base_run" / "captures"
            h_dir = root / "runs" / "head_run" / "captures"
            b_dir.mkdir(parents=True)
            h_dir.mkdir(parents=True)
            (b_dir / "frame-001.png").write_bytes(_png_bytes(64, 48, 25, 25, 25))
            (h_dir / "frame-001.png").write_bytes(_png_bytes(64, 48, 125, 25, 25))

            srv = dash_server.make_server(root, runs_dir=root / "runs", copilot_dir=root / "copilot", host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                q = "base_build=_runs&base_run=base_run&head_build=_runs&head_run=head_run&stretch=1"
                with urllib.request.urlopen(f"{base}/api/visual-diff/raw-image?{q}&side=base", timeout=5) as ra:
                    self.assertEqual(ra.status, 200)
                    self.assertEqual(ra.headers.get("Content-Type"), "image/png")
                with urllib.request.urlopen(f"{base}/api/visual-diff/raw-image?{q}&side=head", timeout=5) as rb:
                    self.assertEqual(rb.status, 200)

                data_url = "data:image/png;base64," + base64.b64encode(_png_bytes(64, 48, 40, 80, 120)).decode("ascii")
                req_post = urllib.request.Request(
                    f"{base}/api/visual-inbox",
                    data=json.dumps({
                        "dataUrl": data_url,
                        "mode": "live",
                        "title": "Synthetic capture",
                        "tags": ["speckle"],
                        "provenance": {"build_tag": "v0.3.9", "commit_sha": "1234abcd", "frame": 10},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_post, timeout=5) as rp:
                    created = json.loads(rp.read().decode("utf-8"))
                    self.assertTrue(created["ok"])
                    item = created["item"]
                    self.assertTrue(item["visual_gate"]["artifact_c_speckles"] is not None)

                req_ann = urllib.request.Request(
                    f"{base}/api/visual-inbox/annotate",
                    data=json.dumps({
                        "id": item["id"],
                        "status": "triaged",
                        "note": "Confirmed on synthetic frame",
                        "markup_data": {"version": 1, "items": [{"tool": "arrow", "color": "#38bdf8", "x1": 0.1, "y1": 0.1, "x2": 0.5, "y2": 0.5}]},
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ann, timeout=5) as ra2:
                    updated = json.loads(ra2.read().decode("utf-8"))["item"]
                    self.assertEqual(updated["status"], "triaged")
                    self.assertEqual(len(updated["markup_data"]["items"]), 1)

                with urllib.request.urlopen(f"{base}{item['raw_url']}", timeout=5) as ri:
                    self.assertEqual(ri.status, 200)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/visual-inbox/image?file=../../bad.png", timeout=5)
                self.assertIn(ctx.exception.code, (400, 403))

                # Shimmer burst in head_run -> /api/visual-diff/shimmer & shimmer-image
                sh_dir = root / "runs" / "head_run" / "shimmer"
                sh_dir.mkdir(parents=True)
                for k in range(12):
                    v = 30 if k % 2 == 0 else 210
                    (sh_dir / f"shimmer-{k + 1:03d}.png").write_bytes(_png_bytes(64, 48, v, v, v))
                with urllib.request.urlopen(f"{base}/api/visual-diff/shimmer?build=_runs&run=head_run", timeout=5) as rsh:
                    sh_json = json.loads(rsh.read().decode("utf-8"))
                    self.assertTrue(sh_json["ok"])
                    self.assertTrue(sh_json["present"])
                    self.assertGreater(sh_json["shimmer"]["shimmer_index"], 10.0)
                with urllib.request.urlopen(f"{base}/api/visual-diff/shimmer-image?build=_runs&run=head_run", timeout=5) as rshi:
                    self.assertEqual(rshi.status, 200)
                    self.assertEqual(rshi.headers.get("Content-Type"), "image/png")
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

    def test_artifact_d_shimmer_tv_mask_and_2tier_benchmark_suite(self):
        import numpy as np
        from PIL import Image

        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 14 frames: animated TV block in center-left [0.3..0.45, 0.3..0.45] is masked out
            frames = []
            for k in range(14):
                arr = np.full((90, 160, 3), 80, dtype=np.uint8)
                tv_val = 20 if k % 2 == 0 else 230
                arr[27:40, 48:72, :] = tv_val
                p = tdir / f"shimmer-{k + 1:03d}.png"
                Image.fromarray(arr, mode="RGB").save(p)
                frames.append(p)

            unmasked = visual_gate.score_shimmer_burst(frames, out_heatmap_png=tdir / "hm1.png")
            self.assertGreater(unmasked["shimmer_index"], 1.0)
            self.assertTrue((tdir / "hm1.png").is_file())

            masked = visual_gate.score_shimmer_burst(
                frames,
                out_heatmap_png=tdir / "hm2.png",
                mask_rects=[(0.28, 0.28, 0.48, 0.48)],
            )
            self.assertEqual(masked["shimmer_index"], 0.0)

            # Tier-1 micro-A-B-A + shimmer burst
            base_dir = tdir / "base_run"
            head_dir = tdir / "head_run"
            for rdir in (base_dir, head_dir):
                rdir.mkdir()
                lines = ["TimeInSeconds,MsBetweenPresents,CPUBusy,GPUBusy"]
                for i in range(60):
                    lines.append(f"{i * 0.016:.3f},16.0,6.0,10.0")
                (rdir / "presentmon.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
            (head_dir / "shimmer").mkdir()
            for k in range(4):
                (head_dir / "shimmer" / f"shimmer-{k + 1:03d}.png").write_bytes(_png_bytes(64, 48, 80, 80, 80))
            t1 = copilot.run_tier1_aba_gate(base_dir, head_dir)
            self.assertTrue(t1["ok"])
            self.assertEqual(t1["tier"], 1)
            self.assertIsNotNone(t1["shimmer_gate"])
            self.assertEqual(t1["shimmer_gate"]["shimmer_index"], 0.0)

            # Tier-2 Multi-Waypoint Suite (4 saved waypoints + stream_settled + cross-platform Linux mode)
            croot = tdir / "copilot"
            data_dir = tdir / "data"
            data_dir.mkdir()
            wp_names = ["wp-1", "wp-2", "wp-3", "wp-4"]
            for idx, wname in enumerate(wp_names):
                res_wp = copilot.save_live_waypoint(
                    wname,
                    croot,
                    pose_override={"attached": True, "cam_pos": [float(idx * 10), 5.0, 2.0], "yaw_deg": 90.0, "time_of_day_sec": 43200.0},
                    snap_png_bytes=_png_bytes(64, 48, 50, 100, 150),
                )
                self.assertTrue(res_wp["ok"])

            def fake_linux_hook(ctx):
                wdir = Path(ctx["out_dir"])
                (wdir / "mangohud.csv").write_text("os,cpu,gpu\nLinux,CPU,GPU\nframetime,fps\n16.6,60.2\n16.6,60.2\n", encoding="utf-8")
                sh = wdir / "shimmer"
                sh.mkdir(exist_ok=True)
                for k in range(12):
                    (sh / f"shimmer-{k + 1:03d}.png").write_bytes(_png_bytes(64, 48, 90, 90, 90))
                return {"captured": True}

            t2 = copilot.run_tier2_waypoint_suite(
                "tier2-wp-check",
                wp_names,
                data_dir,
                croot,
                settle_s=20.0,
                capture_s=5.0,
                shimmer_frames=12,
                platform_mode="linux",
                runner_hook_fn=fake_linux_hook,
                read_pose_fn=lambda: {"attached": True, "applied_seq": 999, "streaming_idle": True, "stream_starved": 0, "cam_back": [0.0, 1.0, 0.0], "cam_pos": [0.0, 5.0, 2.0], "dominant_cam_kind": 0},
                sleep_fn=lambda _s: None,
            )
            self.assertTrue(t2["ok"])
            self.assertEqual(t2["tier"], 2)
            self.assertEqual(t2["waypoint_count"], 4)
            self.assertTrue(t2["all_stream_settled"])
            self.assertEqual(t2["waypoints"][0]["shimmer_gate"]["frame_count"], 12)

    def test_clean_room_scrub_passes_zero_violations(self):
        res = scrub.scrub_tree(REPO_ROOT)
        self.assertTrue(res["ok"], f"Scrub violations: {res['violations']}")
        self.assertEqual(res["violation_count"], 0)


if __name__ == "__main__":
    unittest.main()
