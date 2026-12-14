"""Unit tests for standalone `larp-qa-command-center` (PresentMon, visual-gate, triage, seal, dashboard, scrub-check)."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from larp_qa import (
    bisect,
    cli,
    copilot,
    log_metrics,
    mcp_server,
    pass_viewer,
    pr_watch,
    presentmon,
    scrub,
    seal,
    triage,
    visual_diff,
    visual_gate,
    workers,
)
from larp_qa.dashboard import server as dash_server


class TestLarpQaStandalone(unittest.TestCase):
    def test_presentmon_pacing_compare_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_csv = root / "base.csv"
            head_csv = root / "head.csv"

            def write_pm(path: Path, ft_ms: float, stall_ms: float) -> None:
                lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                t = 0.0
                for i in range(120):
                    ft = stall_ms if i == 60 else ft_ms
                    lines.append(f"{t:.3f},{ft:.3f},{ft * 0.4:.3f},{ft * 0.8:.3f}")
                    t += ft
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_pm(base_csv, 25.0, 280.0)
            write_pm(head_csv, 20.0, 20.0)

            comp = presentmon.compare_runs(base_csv, head_csv)
            self.assertTrue(comp["ok"])
            self.assertGreater(comp["delta"]["fps_mean"], 5.0)
            self.assertLess(comp["delta"]["ft_p99_ms"], 0.0)
            self.assertLess(comp["delta"]["ft_p999_ms"], 0.0)
            self.assertEqual(comp["base"]["stalls_250ms"], 1)
            self.assertEqual(comp["head"]["stalls_250ms"], 0)
            md = presentmon.format_compare_markdown(comp, base_label="Base", head_label="Head")
            self.assertIn("FrameTime p999", md)
            self.assertIn("Stalls >250ms/min", md)

    def test_visual_gate_numeric_sort_dark_skip_and_abc(self) -> None:
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            cap = run_dir / "captures"
            cap.mkdir()
            dark = np.zeros((540, 960, 3), dtype=np.uint8)
            for n in (1, 4, 8, 16):
                Image.fromarray(dark, mode="RGB").save(cap / f"frame-{n}.png")

            arr = np.full((540, 960, 3), 120, dtype=np.uint8)
            for y in range(300, 420):
                arr[y, 500:800, :] = min(185, 100 + ((y - 300) // 8) * 3)
            for idx in range(10):
                arr[120 + idx * 10, 400 + idx * 15, :] = 200
            for tx in (30, 31):
                for ty in (20, 21):
                    arr[ty * 12:(ty + 1) * 12, tx * 12:(tx + 1) * 12, :] = 0
            Image.fromarray(arr, mode="RGB").save(cap / "frame-3610.png")

            names = [p.name for p in visual_gate.find_run_screenshots(run_dir)]
            self.assertEqual(names[-1], "frame-3610.png")
            sc = visual_gate.score_run_artifacts(run_dir, max_images=5)
            self.assertTrue(sc["present"])
            self.assertEqual(sc["skipped_dark_frames"], 4)
            self.assertEqual(sc["scored_count"], 1)
            self.assertEqual(sc["max_strict_black_tiles"], 4)
            self.assertGreater(sc["max_speckle_per_mp_20"], 0.0)
            self.assertGreater(sc["max_banding_step_ge2_per_1k"], 0.0)
            sc_single = visual_gate.score_run_artifacts(cap / "frame-3610.png", max_images=5)
            self.assertTrue(sc_single["present"])
            self.assertEqual(sc_single["scored_count"], 1)

    def test_triage_dred_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "run-ok"
            rdir.mkdir()
            (rdir / "play.log").write_text("INFO startup ok\n", encoding="utf-8")
            (rdir / "telemetry.jsonl").write_text('{"fps": 48.0, "draws": 4200, "vram_mb": 6100.0, "shared_mb": 900.0, "dropped": 0}\n', encoding="utf-8")
            res = triage.triage_run(rdir)
            self.assertTrue(res["ok"])
            self.assertEqual(res["verdict"], "PASS")
            self.assertEqual(res["telemetry"]["fps_med"], 48.0)

            rfail = Path(td) / "run-fail"
            rfail.mkdir()
            (rfail / "play.log").write_text("ERROR DXGI_ERROR_DEVICE_REMOVED breadcrumb_op=31\n", encoding="utf-8")
            res2 = triage.triage_run(rfail)
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["dred_breadcrumbs"][0]["name"], "DISPATCHRAYS")

    def test_seal_check_mimalloc_policies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "wave5"
            exe = sdir / "bin" / "larp.exe"
            exe.parent.mkdir(parents=True)
            data = b"MZ...mi_malloc..."
            exe.write_bytes(data)
            (sdir / "larp-seal.json").write_text(
                json.dumps({"tag": "wave5", "commit_sha": "ecbd66eb", "executable": str(exe), "executable_sha256": hashlib.sha256(data).hexdigest()}),
                encoding="utf-8",
            )
            self.assertTrue(seal.check_seal(sdir, mimalloc_policy="allow")["ok"])
            self.assertTrue(seal.check_seal(sdir, mimalloc_policy="require")["ok"])
            self.assertFalse(seal.check_seal(sdir, mimalloc_policy="forbid")["ok"])

    def test_dashboard_http_sse_and_host_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv = dash_server.make_server(root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events", timeout=5) as resp:
                    self.assertIn("event: snapshot", resp.read().decode("utf-8"))
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"Host": "evil.example.com"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_scrub_check_self_test_and_cli(self) -> None:
        res = scrub.scrub_tree(REPO_ROOT)
        self.assertTrue(res["ok"], f"scrub violations: {res['violations']}")
        self.assertEqual(res["violation_count"], 0)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["scrub-check", str(REPO_ROOT), "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_copilot_capture_and_fixtures(self) -> None:
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Clean failure when no larp.exe is running
            res_none = copilot.copilot_capture("deck", seconds=5, frames=2, out_dir=root / "none", find_proc_fn=lambda pid: None)
            self.assertFalse(res_none["ok"])

            # 2. Mocked OS-boundary end-to-end capture
            class FakePopen:
                def __init__(self, cmd, **kw):
                    csv_p = Path(cmd[cmd.index("--output_file") + 1])
                    lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                    t = 0.0
                    for i in range(40):
                        ft = 215.0 if i == 10 else 18.0
                        lines.append(f"{t:.3f},{ft:.3f},6.0,14.0")
                        t += ft
                    csv_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

                def wait(self, timeout=None):
                    return 0

                def terminate(self):
                    pass

            def fake_cap(png_path: Path, *, hwnd: int):
                Image.fromarray(np.full((540, 960, 3), 100, dtype=np.uint8), mode="RGB").save(png_path)
                return {"ok": True}

            res = copilot.copilot_capture(
                "shoreline",
                seconds=10,
                frames=2,
                out_dir=root / "cap",
                stretch=10,
                beep=True,
                find_proc_fn=lambda pid: {"pid": 1234, "hwnd": 5678, "title": "LARP"},
                capture_png_fn=fake_cap,
                presentmon_exe_fn=lambda: Path("PresentMon.exe"),
                popen_fn=FakePopen,
                sleep_fn=lambda dt: None,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["frames_captured"], 2)
            self.assertEqual(len(res["stretched_files"]), 2)
            self.assertTrue((root / "cap" / "captures" / "stretch10x_frame-001.png").is_file())
            self.assertEqual(res["presentmon"]["gt_200ms_count"], 1)
            self.assertTrue((root / "cap" / "copilot_summary.json").is_file())

            # PresentMon bin/ auto-discovery
            pm_dir = root / "pm_root" / "bin"
            pm_dir.mkdir(parents=True)
            pm_bin = pm_dir / "PresentMon-2.6.0-x64.exe"
            pm_bin.write_bytes(b"MZ")
            self.assertEqual(copilot._find_presentmon_exe(root / "pm_root"), pm_bin)

            # 3. Fixture snapshot & list CLI + tamper check
            src = root / "profile_data"
            src.mkdir()
            (src / "slot.sav").write_bytes(b"SLOT-01")
            froot = root / "fixtures"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = cli.main(["fixture-snapshot", "--name", "shoreline", "--data-dir", str(src), "--fixtures-root", str(froot), "--commit-sha", "abc123", "--json"])
            self.assertEqual(rc1, 0)
            self.assertEqual(json.loads(buf.getvalue())["manifest"]["file_count"], 1)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["fixture-list", "--fixtures-root", str(froot), "--json"])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())["ok"])

    def test_pass_viewer_and_5tab_dashboard_security(self) -> None:
        import struct
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "wave5" / "runs" / "r1"
            (run_dir / "captures").mkdir(parents=True)
            img_p = run_dir / "captures" / "frame-001.png"
            Image.fromarray(np.full((16, 16, 3), 12, dtype=np.uint8), mode="RGB").save(img_p)

            # Synthetic PRB1 R8_UNORM reactive mask, R32_FLOAT depth, R16G16_FLOAT mv, R16G16B16A16_FLOAT hdr
            def write_prb1(p: Path, w: int, h: int, fmt: int, pitch: int, payload: bytes) -> None:
                p.write_bytes(b"PRB1" + struct.pack("<IIIII", w, h, fmt, pitch, 24) + payload)

            p_hm = run_dir / "reactive.prb1"
            write_prb1(p_hm, 8, 8, 61, 8, bytes([128] * 64))
            p_dp = run_dir / "depth.prb1"
            write_prb1(p_dp, 8, 8, 41, 32, np.linspace(0.0, 1.0, 64, dtype=np.float32).tobytes())
            p_mv = run_dir / "mv.prb1"
            write_prb1(p_mv, 8, 8, 34, 32, np.zeros((8, 8, 2), dtype=np.float16).tobytes())
            p_hdr = run_dir / "hdr.prb1"
            write_prb1(p_hdr, 8, 8, 10, 64, np.ones((8, 8, 4), dtype=np.float16).tobytes())

            (run_dir / "pass_manifest.json").write_text(json.dumps({
                "passes": [
                    {"name": "reactive", "file": "reactive.prb1", "dxgi_format": "R8_UNORM", "default_mode": "heatmap"},
                    {"name": "depth", "file": "depth.prb1", "dxgi_format": "R32_FLOAT", "default_mode": "depth"},
                    {"name": "mv", "file": "mv.prb1", "dxgi_format": "R16G16_FLOAT", "default_mode": "mv"},
                    {"name": "hdr", "file": "hdr.prb1", "dxgi_format": "R16G16B16A16_FLOAT", "default_mode": "tonemap"},
                ]
            }), encoding="utf-8")

            for p_buf, mode in ((img_p, "raw"), (p_hm, "heatmap"), (p_dp, "depth"), (p_mv, "mv"), (p_hdr, "tonemap")):
                out_png = pass_viewer.decode_buffer_to_png(p_buf, mode=mode, stretch=10.0)
                self.assertTrue(out_png.is_file())

            plist = pass_viewer.list_run_passes(run_dir)
            self.assertEqual(plist["count"], 5)

            # 5-tab dashboard routes + POST Origin guard + path-traversal guard + external --runs-dir
            ext_runs = root / "ext_runs"
            (ext_runs / "ext-r1" / "captures").mkdir(parents=True)
            Image.fromarray(np.full((16, 16, 3), 24, dtype=np.uint8), mode="RGB").save(ext_runs / "ext-r1" / "captures" / "frame-001.png")
            srv = dash_server.make_server(root, runs_dir=ext_runs, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r_html:
                    html = r_html.read().decode("utf-8")
                    self.assertIn("Live Co-Pilot", html)
                    self.assertIn("Pass Inspector", html)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs", timeout=5) as r_runs:
                    run_names = {(x["build"], x["run"]) for x in json.loads(r_runs.read().decode("utf-8"))["runs"]}
                    self.assertIn(("_runs", "ext-r1"), run_names)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/passes?build=_runs&run=ext-r1", timeout=5) as r_ep:
                    self.assertEqual(json.loads(r_ep.read().decode("utf-8"))["count"], 1)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/passes?build=wave5&run=r1", timeout=5) as r_p:
                    self.assertEqual(json.loads(r_p.read().decode("utf-8"))["count"], 5)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/image?build=wave5&run=r1&file=captures/frame-001.png&stretch=10", timeout=5) as r_i:
                    self.assertTrue(r_i.read().startswith(b"\x89PNG"))
                # Path traversal blocked
                with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/image?build=wave5&run=r1&file=../../secret.txt", timeout=5)
                self.assertEqual(ctx_trav.exception.code, 403)
                # Cross-origin POST blocked
                req_post = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/capture",
                    data=b'{"scene":"x"}',
                    headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_post:
                    urllib.request.urlopen(req_post, timeout=5)
                self.assertEqual(ctx_post.exception.code, 403)
                # Invalid / traversal scene name on POST /api/copilot/capture rejected with 400
                for bad_scene in ("..", ".", ".hidden", "../escape"):
                    with self.assertRaises(ValueError):
                        copilot.copilot_capture(bad_scene, out_dir=root / "bad", find_proc_fn=lambda pid: None)
                    with self.assertRaises(ValueError):
                        copilot.fixture_snapshot(bad_scene, run_dir, fixtures_root=root / "fx")
                    req_bad = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/copilot/capture",
                        data=json.dumps({"scene": bad_scene}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                        urllib.request.urlopen(req_bad, timeout=5)
                    self.assertEqual(ctx_bad.exception.code, 400)

                # New Tier-1 routes: waypoints save/list, live-ctrl allowlist, passes-now
                req_wp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/waypoints/save",
                    data=json.dumps({"name": "pier-view", "cam_pos": [1.5, 2.5, 3.5], "yaw_deg": 45.0, "pitch_deg": -5.0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_wp, timeout=5) as r_wp:
                    self.assertTrue(json.loads(r_wp.read().decode("utf-8"))["ok"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/copilot/waypoints", timeout=5) as r_wl:
                    wl = json.loads(r_wl.read().decode("utf-8"))
                    self.assertEqual(wl["count"], 1)
                    self.assertEqual(wl["waypoints"][0]["name"], "pier-view")
                # Waypoint traversal rejected with 400
                req_wp_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/waypoints/save",
                    data=json.dumps({"name": "../escape"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_wp_bad:
                    urllib.request.urlopen(req_wp_bad, timeout=5)
                self.assertEqual(ctx_wp_bad.exception.code, 400)

                # live-ctrl allowlist works & rejects unknown keys
                req_lc = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/live-ctrl",
                    data=json.dumps({"scene": "pier", "settings": {"rr": True, "aniso_16": "on"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_lc, timeout=5) as r_lc:
                    self.assertTrue(json.loads(r_lc.read().decode("utf-8"))["ok"])
                with self.assertRaises(ValueError):
                    copilot.write_live_ctrl(root / "lc_bad", {"evil_key": "1"})

                # passes-now trigger
                req_pn = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/passes-now",
                    data=json.dumps({"scene": "pier"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_pn, timeout=5) as r_pn:
                    pn = json.loads(r_pn.read().decode("utf-8"))
                    self.assertTrue(pn["ok"])
                    self.assertTrue(Path(pn["path"]).is_file())
            finally:
                srv.shutdown()
                srv.server_close()

    def test_r11g11b10_float_decode(self) -> None:
        import struct
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            # Pack R=1.0 (exp=15<<6=0x3C0), G=2.0 (exp=16<<6=0x400), B=0.5 (exp=14<<5=0x1C0)
            packed = (0x3C0) | (0x400 << 11) | (0x1C0 << 22)
            payload = np.full((8, 8), packed, dtype=np.uint32).tobytes()
            rgb = pass_viewer.decode_r11g11b10_float(payload, width=8, height=8)
            self.assertAlmostEqual(float(rgb[0, 0, 0]), 1.0, places=3)
            self.assertAlmostEqual(float(rgb[0, 0, 1]), 2.0, places=3)
            self.assertAlmostEqual(float(rgb[0, 0, 2]), 0.5, places=3)

            prb = Path(td) / "hdr_r11.prb1"
            prb.write_bytes(b"PRB1" + struct.pack("<IIIII", 8, 8, 26, 32, 24) + payload)
            for m in ("raw", "tonemap", "heatmap", "depth", "mv", "r11g11b10"):
                out_png = pass_viewer.decode_buffer_to_png(prb, mode=m, stretch=1.0)
                self.assertTrue(out_png.is_file())

    def test_compare_endpoint_cache_and_intptr_unwrap(self) -> None:
        self.assertEqual(copilot._unwrap_int({"value": 525008}), 525008)
        self.assertEqual(copilot._unwrap_int(4242), 4242)
        self.assertEqual(copilot._unwrap_int(None), 0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r1 = root / "runs" / "b1"
            r2 = root / "runs" / "h1"
            r1.mkdir(parents=True)
            r2.mkdir(parents=True)
            for rdir, ft in ((r1, 30.0), (r2, 20.0)):
                lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                for i in range(40):
                    lines.append(f"{i * ft:.3f},{ft:.3f},5.0,12.0")
                (rdir / "presentmon.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

            c1 = dash_server.collect_runs(root, root / "runs")
            c2 = dash_server.collect_runs(root, root / "runs")
            self.assertEqual(len(c1), 2)
            self.assertEqual(c1, c2)

            srv = dash_server.make_server(root, runs_dir=root / "runs", host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}/api/compare?base_build=_runs&base_run=b1&head_build=_runs&head_run=h1"
                with urllib.request.urlopen(url, timeout=5) as r:
                    data = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(data["ok"])
                    self.assertGreater(data["compare"]["delta"]["fps_mean"], 10.0)
                    self.assertIn("FrameTime p99", data["markdown"])
                # Invalid from_s returns 400
                bad_url = f"http://127.0.0.1:{port}/api/compare?base_build=_runs&base_run=b1&head_build=_runs&head_run=h1&from_s=abc"
                with self.assertRaises(urllib.error.HTTPError) as ctx_fs:
                    urllib.request.urlopen(bad_url, timeout=5)
                self.assertEqual(ctx_fs.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v022_passes_now_copilot_runs_prb1_formats_and_env_presentmon(self) -> None:
        import os
        import struct
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            croot = root / "copilot"
            (croot / "waypoints").mkdir(parents=True)
            scene_dir = croot / "live-scene"
            scene_dir.mkdir(parents=True)
            Image.fromarray(np.full((16, 16, 3), 64, dtype=np.uint8), mode="RGB").save(scene_dir / "frame-4096.png")
            Image.fromarray(np.full((16, 16, 3), 96, dtype=np.uint8), mode="RGB").save(scene_dir / "frame-8192.png")

            # 1. collect_runs includes _copilot, excludes waypoints, invalidates on passes-*/pass_manifest.json
            runs_before = dash_server.collect_runs(root, copilot_dir=croot)
            keys = {(r["build"], r["run"]) for r in runs_before}
            self.assertIn(("_copilot", "live-scene"), keys)
            self.assertNotIn(("_copilot", "waypoints"), keys)

            sig_before = dash_server._dir_sig(scene_dir)
            p100 = scene_dir / "passes-0100"
            p200 = scene_dir / "passes-0200"
            p100.mkdir()
            p200.mkdir()

            def write_prb1(p: Path, w: int, h: int, fmt: int, pitch: int, payload: bytes) -> None:
                p.write_bytes(b"PRB1" + struct.pack("<IIIII", w, h, fmt, pitch, 24) + payload)

            # RGBA8 (28): R=200, G=50, B=10, A=255
            rgba_px = np.tile(np.array([200, 50, 10, 255], dtype=np.uint8), (8, 8, 1))
            p_rgba = p100 / "rgba8.prb1"
            write_prb1(p_rgba, 8, 8, 28, 32, rgba_px.tobytes())

            # BGRA8 (87): B=10, G=50, R=200, A=255 -> decoded RGB should be (200, 50, 10)
            bgra_px = np.tile(np.array([10, 50, 200, 255], dtype=np.uint8), (8, 8, 1))
            p_bgra = p100 / "bgra8.prb1"
            write_prb1(p_bgra, 8, 8, 87, 32, bgra_px.tobytes())

            # R10G10B10A2_UNORM (24): R=1023, G=512, B=0, A=3
            packed_10 = (1023) | (512 << 10) | (0 << 20) | (3 << 30)
            p_r10 = p200 / "r10g10b10a2.prb1"
            write_prb1(p_r10, 8, 8, 24, 32, np.full((8, 8), packed_10, dtype=np.uint32).tobytes())

            # D32_FLOAT (40): 4 B/px float32
            p_d32 = p200 / "depth40.prb1"
            write_prb1(p_d32, 8, 8, 40, 32, np.linspace(0.0, 1.0, 64, dtype=np.float32).tobytes())

            # R32_FLOAT_X8X24_TYPELESS (21): 8 B/px (float32 depth + u32 stencil)
            d21 = np.zeros((8, 8, 2), dtype=np.float32)
            d21[:, :, 0] = np.linspace(0.0, 1.0, 64, dtype=np.float32).reshape((8, 8))
            p_d21 = p200 / "depth21.prb1"
            write_prb1(p_d21, 8, 8, 21, 64, d21.tobytes())

            (p100 / "pass_manifest.json").write_text(json.dumps({
                "passes": [
                    {"name": "rgba8", "file": "rgba8.prb1", "dxgi_format": 28, "default_mode": "raw"},
                    {"name": "bgra8", "file": "bgra8.prb1", "dxgi_format": 87, "default_mode": "raw"},
                ]
            }), encoding="utf-8")
            (p200 / "pass_manifest.json").write_text(json.dumps({
                "passes": [
                    {"name": "r10", "file": "r10g10b10a2.prb1", "dxgi_format": 24, "default_mode": "raw"},
                    {"name": "d40", "file": "depth40.prb1", "dxgi_format": 40, "default_mode": "depth"},
                    {"name": "d21", "file": "depth21.prb1", "dxgi_format": 21, "default_mode": "depth"},
                ]
            }), encoding="utf-8")

            sig_after = dash_server._dir_sig(scene_dir)
            self.assertNotEqual(sig_before, sig_after)

            # Verify PRB1 format decoding exactness
            with Image.open(pass_viewer.decode_buffer_to_png(p_rgba, mode="raw")) as im:
                self.assertEqual(im.getpixel((0, 0)), (200, 50, 10))
            with Image.open(pass_viewer.decode_buffer_to_png(p_bgra, mode="raw")) as im:
                self.assertEqual(im.getpixel((0, 0)), (200, 50, 10))
            with Image.open(pass_viewer.decode_buffer_to_png(p_r10, mode="raw")) as im:
                r, g, b = im.getpixel((0, 0))
                self.assertEqual(r, 255)
                self.assertAlmostEqual(g, 127, delta=1)
                self.assertEqual(b, 0)
            for dp in (p_d32, p_d21):
                for m in ("depth", "raw"):
                    out_p = pass_viewer.decode_buffer_to_png(dp, mode=m)
                    self.assertTrue(out_p.is_file())

            # Verify list_run_passes puts newest passes-0200 first and includes top-level frame-*.png
            plist = pass_viewer.list_run_passes(scene_dir)
            files = [x["file"] for x in plist["passes"]]
            self.assertTrue(files[0].startswith("passes-0200/"))
            self.assertIn("frame-8192.png", files)
            self.assertIn("frame-4096.png", files)

            # 2. POST /api/copilot/passes-now writes directly into <copilot_dir>/<scene>/passes_now
            srv = dash_server.make_server(root, copilot_dir=croot, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req_pn = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/passes-now",
                    data=json.dumps({"scene": "live-scene"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_pn, timeout=5) as r_pn:
                    pn = json.loads(r_pn.read().decode("utf-8"))
                    self.assertTrue(pn["ok"])
                    self.assertEqual(Path(pn["path"]).resolve(), (scene_dir / "passes_now").resolve())
                    self.assertTrue((scene_dir / "passes_now").is_file())
                    self.assertFalse((scene_dir / "captures" / "passes_now").exists())
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs", timeout=5) as r_runs:
                    r_pairs = {(x["build"], x["run"]) for x in json.loads(r_runs.read().decode("utf-8"))["runs"]}
                    self.assertIn(("_copilot", "live-scene"), r_pairs)
            finally:
                srv.shutdown()
                srv.server_close()

            # 3. _find_presentmon_exe honors LARP_PRESENTMON env var
            env_pm = root / "custom_pm.exe"
            env_pm.write_bytes(b"MZ")
            prev_env = os.environ.get("LARP_PRESENTMON")
            os.environ["LARP_PRESENTMON"] = str(env_pm)
            try:
                self.assertEqual(copilot._find_presentmon_exe(root / "empty_repo"), env_pm)
            finally:
                if prev_env is None:
                    os.environ.pop("LARP_PRESENTMON", None)
                else:
                    os.environ["LARP_PRESENTMON"] = prev_env

    def test_pass_viewer_natural_numeric_sort(self) -> None:
        import struct
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "nat-run"
            rdir.mkdir()
            img = Image.fromarray(np.full((8, 8, 3), 80, dtype=np.uint8), mode="RGB")
            for n in (1, 8, 64, 4096):
                img.save(rdir / f"frame-{n}.png")
            for pnum in (999, 1000):
                pdir = rdir / f"passes-{pnum}"
                pdir.mkdir()
                buf = pdir / "buf.prb1"
                buf.write_bytes(b"PRB1" + struct.pack("<IIIII", 4, 4, 28, 16, 24) + bytes(64))
                (pdir / "pass_manifest.json").write_text(
                    json.dumps({"passes": [{"name": f"p{pnum}", "file": "buf.prb1", "dxgi_format": 28}]}),
                    encoding="utf-8",
                )

            plist = pass_viewer.list_run_passes(rdir)
            files = [x["file"] for x in plist["passes"]]
            self.assertLess(files.index("passes-1000/buf.prb1"), files.index("passes-999/buf.prb1"))
            self.assertLess(files.index("frame-4096.png"), files.index("frame-8.png"))
            self.assertLess(files.index("frame-64.png"), files.index("frame-8.png"))

    def test_v023_dxgi27_90_bench_ctrl_v2_and_tier2_routes(self) -> None:
        import struct
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. DXGI_27 (R8G8B8A8_TYPELESS) & DXGI_90 (B8G8R8A8_TYPELESS) RGB decode
            def write_prb1(p: Path, w: int, h: int, fmt: int, pitch: int, payload: bytes) -> None:
                p.write_bytes(b"PRB1" + struct.pack("<IIIII", w, h, fmt, pitch, 24) + payload)

            p27 = root / "albedo27.prb1"
            write_prb1(p27, 8, 8, 27, 32, np.tile(np.array([180, 90, 30, 255], dtype=np.uint8), (8, 8, 1)).tobytes())
            p90 = root / "bgra90.prb1"
            write_prb1(p90, 8, 8, 90, 32, np.tile(np.array([30, 90, 180, 255], dtype=np.uint8), (8, 8, 1)).tobytes())
            with Image.open(pass_viewer.decode_buffer_to_png(p27, mode="raw")) as im27:
                self.assertEqual(im27.getpixel((0, 0)), (180, 90, 30))
            with Image.open(pass_viewer.decode_buffer_to_png(p90, mode="raw")) as im90:
                self.assertEqual(im90.getpixel((0, 0)), (180, 90, 30))

            # 2. BenchCtrlV2 seqlock unpack (odd-seq retry + offsets_verified + orbit_detected)
            def pack_v2(pose_seq: int, status_flags: int, cam_kind: int) -> bytes:
                return struct.pack(
                    copilot._BENCH_V2_FMT,
                    copilot.BENCH_CTRL_MAGIC, 2, 77, status_flags, 3, 3,
                    0x7FF600000000, 120, 4500, 999,
                    1.0, 0.0, 0.0, 0.0,   # cam_right
                    0.0, 0.0, 1.0, 0.0,   # cam_up
                    0.0, -1.0, 0.0, 0.0,  # cam_back -> forward = (0, +1, 0) => yaw=+90 deg, pitch=0
                    10.0, 20.0, 5.0, 1.0, # cam_pos
                    0.1, 5000.0, 60.0, 1.7778, # cam_persp
                    1024, 4096, 0, 0,     # stream_*
                    pose_seq, 50,         # pose_seq, poll_interval_ms
                    100.5, -200.25, 12.0, 1.5708,  # player_pos
                    43200.0,              # time_of_day_sec (12:00)
                    cam_kind,             # dominant_cam_kind
                )

            snaps = iter([pack_v2(5, 1 << 6, 2), pack_v2(6, 1 << 6, 2), pack_v2(6, 1 << 6, 2)])
            pose = copilot.read_bench_pose(read_bytes_fn=lambda: next(snaps))
            self.assertTrue(pose["attached"])
            self.assertTrue(pose["offsets_verified"])
            self.assertTrue(pose["orbit_detected"])
            self.assertEqual(pose["pose_seq"], 6)
            self.assertAlmostEqual(pose["yaw_deg"], 90.0, places=2)
            self.assertAlmostEqual(pose["pitch_deg"], 0.0, places=2)
            self.assertEqual(pose["player_pos"][:3], [100.5, -200.25, 12.0])

            # Non-finite shared-memory floats (NaN/inf) serialize cleanly with allow_nan=False
            nan_buf = struct.pack(
                copilot._BENCH_V2_FMT,
                copilot.BENCH_CTRL_MAGIC, 2, 78, 0, 0, 0,
                0x7FF600000000, 1, 100, 1,
                float("nan"), 0.0, 0.0, 0.0,
                0.0, 0.0, 1.0, 0.0,
                float("nan"), float("inf"), 0.0, 0.0,
                float("inf"), 0.0, 0.0, 1.0,
                0.1, 5000.0, 60.0, 1.7778,
                0, 0, 0, 0,
                8, 50,
                float("nan"), float("-inf"), 0.0, float("nan"),
                float("nan"),
                1,
            )
            nan_pose = copilot.parse_bench_ctrl_v2(nan_buf)
            self.assertTrue(nan_pose["attached"])
            self.assertIsNone(nan_pose["player_pos"][0])
            self.assertIsNone(nan_pose["yaw_deg"])
            self.assertIsNone(nan_pose["pitch_deg"])
            self.assertIsNone(nan_pose["time_of_day_sec"])
            self.assertTrue(json.dumps(nan_pose, allow_nan=False))

            # 3. bench_mod.ini atomic monotonic seq + bounds/allowlist rejection
            bm_dir = root / "bm"
            r1 = copilot.write_bench_mod_ini(bm_dir, teleport=[10.0, -20.0, 5.5, 90.0], time_of_day="14:30", freeze_time=True, weather="EXTRASUNNY")
            self.assertEqual(r1["seq"], 1)
            r2 = copilot.write_bench_mod_ini(bm_dir, weather="CLEAR")
            self.assertEqual(r2["seq"], 2)
            for bad_kw in (
                {"teleport": [25000.0, 0.0, 0.0, 0.0]},
                {"teleport": [float("nan"), 0.0, 0.0, 0.0]},
                {"time_of_day": "25:00"},
                {"weather": "SUNNY; rm -rf"},
                {"freeze_time": "yes"},
            ):
                with self.assertRaises(ValueError):
                    copilot.write_bench_mod_ini(bm_dir, **bad_kw)

            # 4. Waypoint CRUD (save, list, delete)
            croot = root / "copilot"
            copilot.save_waypoint("wp-a", croot, cam_pos=[1.0, 2.0, 3.0], yaw_deg=45.0)
            self.assertEqual(copilot.list_waypoints(croot)["count"], 1)
            self.assertTrue(copilot.delete_waypoint("wp-a", croot)["deleted"])
            self.assertEqual(copilot.list_waypoints(croot)["count"], 0)

            # 5. Dashboard GET /api/copilot/pose & POST /api/copilot/bench-mod (200, 400, 403)
            srv = dash_server.make_server(root, copilot_dir=croot, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/copilot/pose", timeout=5) as rp:
                    self.assertTrue(json.loads(rp.read().decode("utf-8"))["ok"])
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/bench-mod",
                    data=json.dumps({"scene": "pier", "time_of_day": "12:00", "freeze_time": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as rbm:
                    self.assertEqual(json.loads(rbm.read().decode("utf-8"))["seq"], 1)
                req_bad = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/bench-mod",
                    data=json.dumps({"scene": "pier", "teleport": [99999.0, 0.0, 0.0, 0.0]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(req_bad, timeout=5)
                self.assertEqual(ctx_400.exception.code, 400)
                req_xorig = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/bench-mod",
                    data=json.dumps({"scene": "pier", "weather": "CLEAR"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    urllib.request.urlopen(req_xorig, timeout=5)
                self.assertEqual(ctx_403.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v024_pose_delta_anti_orbit_batch_and_route(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. compute_pose_delta: match, orbit, drift, NaN
            ref = {"cam_back": [0.0, -1.0, 0.0, 0.0], "cam_up": [0.0, 0.0, 1.0, 0.0], "cam_pos": [10.0, 20.0, 5.0, 1.0], "dominant_cam_kind": 1}
            same = dict(ref)
            d_ok = copilot.compute_pose_delta(ref, same)
            self.assertTrue(d_ok["pose_matched"])
            self.assertFalse(d_ok["orbit_detected"])
            self.assertAlmostEqual(d_ok["dot_back"], 1.0, places=5)
            self.assertAlmostEqual(d_ok["pos_err_m"], 0.0, places=4)

            d_orb = copilot.compute_pose_delta(ref, {**ref, "dominant_cam_kind": 2})
            self.assertTrue(d_orb["orbit_detected"])
            self.assertFalse(d_orb["pose_matched"])

            d_drift = copilot.compute_pose_delta(ref, {**ref, "cam_pos": [15.0, 20.0, 5.0, 1.0]})
            self.assertFalse(d_drift["pose_matched"])
            self.assertGreater(d_drift["pos_err_m"], 4.9)

            d_nan = copilot.compute_pose_delta(ref, {"cam_back": [float("nan"), 0.0, 0.0], "cam_up": [0.0, 0.0, 1.0], "cam_pos": [float("inf"), 0.0, 0.0], "dominant_cam_kind": 1})
            self.assertIsNone(d_nan["dot_back"])
            self.assertIsNone(d_nan["pos_err_m"])
            self.assertFalse(d_nan["pose_matched"])
            self.assertTrue(json.dumps(d_nan, allow_nan=False))

            # 2. generate_anti_orbit_script (strict seconds suffix required by gameinput/script.rs)
            import re

            script_p = copilot.generate_anti_orbit_script(root / "anti_orbit.txt", press_a_times=(25, 35), keepalive_start_s=75, keepalive_end_s=87, interval_s=6.0)
            lines = script_p.read_text(encoding="utf-8").splitlines()
            self.assertIn("25.00s press A 250", lines)
            self.assertIn("35.00s press A 250", lines)
            self.assertIn("75.00s stick r 0.02 0.0", lines)
            self.assertIn("75.04s stick r -0.02 0.0", lines)
            self.assertIn("75.08s stick r 0 0", lines)
            self.assertIn("87.00s stick r 0.02 0.0", lines)
            line_re = re.compile(r"^\d+(?:\.\d+)?s\s+(?:press|stick)\b")
            for ln in lines:
                if ln.strip() and not ln.strip().startswith("#"):
                    self.assertRegex(ln, line_re)

            # 3. Mocked run_tier2_4scene_batch (detached guard + full 4-scene run)
            croot = root / "copilot"
            ddir = root / "data_iso"
            ddir.mkdir()
            res_det = copilot.run_tier2_4scene_batch("b0", ddir, croot, read_pose_fn=lambda: {"attached": False})
            self.assertFalse(res_det["ok"])

            class FakeBatchPopen:
                def __init__(self, cmd, **kw):
                    csv_p = Path(cmd[cmd.index("--output_file") + 1])
                    rows = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                    for i in range(30):
                        rows.append(f"{i * 20.0:.3f},20.000,6.0,15.0")
                    csv_p.write_text("\n".join(rows) + "\n", encoding="utf-8")

                def wait(self, timeout=None):
                    return 0

                def terminate(self):
                    pass

            progress_events: list[dict[str, object]] = []
            seq_state = {"applied": 10}
            res_batch = copilot.run_tier2_4scene_batch(
                "w7-batch",
                ddir,
                croot,
                settle_s=15.0,
                capture_s=15.0,
                idle_orbit_guard=True,
                progress_cb=progress_events.append,
                read_pose_fn=lambda: {**ref, "attached": True, "offsets_verified": True, "applied_seq": seq_state["applied"], "stream_starved": 0},
                find_proc_fn=lambda pid: {"pid": 4321, "hwnd": 1111, "title": "LARP"},
                presentmon_exe_fn=lambda: Path("PresentMon.exe"),
                popen_fn=FakeBatchPopen,
                sleep_fn=lambda dt: None,
            )
            self.assertTrue(res_batch["ok"])
            self.assertEqual(res_batch["scene_count"], 4)
            self.assertTrue(res_batch["all_pose_matched"])
            self.assertFalse(res_batch["any_orbit_detected"])
            self.assertTrue((croot / "w7-batch" / "batch_4scene_summary.json").is_file())
            self.assertTrue((croot / "w7-batch" / "sunlit-noon_presentmon.csv").is_file())
            self.assertGreater(len(progress_events), 4)

            # 4. POST /api/copilot/batch-4scene (403 cross-origin, 400 bad bounds, 409 busy)
            srv = dash_server.make_server(root, copilot_dir=croot, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 403 cross-origin
                req_403 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/batch-4scene",
                    data=json.dumps({"scene_prefix": "b1"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as c403:
                    urllib.request.urlopen(req_403, timeout=5)
                self.assertEqual(c403.exception.code, 403)

                # 400 bad bounds / traversal
                for bad_body in (
                    {"scene_prefix": "../escape", "settle_s": 15, "capture_s": 15},
                    {"scene_prefix": "b1", "settle_s": 0.5, "capture_s": 15},
                    {"scene_prefix": "b1", "settle_s": 15, "capture_s": 200},
                ):
                    req_400 = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/copilot/batch-4scene",
                        data=json.dumps(bad_body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as c400:
                        urllib.request.urlopen(req_400, timeout=5)
                    self.assertEqual(c400.exception.code, 400)

                # 409 busy when another batch worker holds busy flag
                gate = threading.Event()
                orig_batch = copilot.run_tier2_4scene_batch
                try:
                    def _slow_batch(*args, **kwargs):
                        gate.wait(timeout=3.0)
                        return {"ok": True}

                    copilot.run_tier2_4scene_batch = _slow_batch  # type: ignore[assignment]
                    req_start = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/copilot/batch-4scene",
                        data=json.dumps({"scene_prefix": "b-busy", "settle_s": 5, "capture_s": 5}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_start, timeout=5) as r202:
                        self.assertEqual(r202.status, 202)
                    req_409 = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/copilot/batch-4scene",
                        data=json.dumps({"scene_prefix": "b-busy2", "settle_s": 5, "capture_s": 5}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as c409:
                        urllib.request.urlopen(req_409, timeout=5)
                    self.assertEqual(c409.exception.code, 409)
                finally:
                    gate.set()
                    copilot.run_tier2_4scene_batch = orig_batch  # type: ignore[assignment]
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v030_play_log_parser_and_wave_decomposition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "base"
            hdir = root / "head"
            bdir.mkdir()
            hdir.mkdir()

            def write_pm_csv(path: Path, ft_ms: float, cpu_ms: float, gpu_ms: float) -> None:
                lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                t = 0.0
                for _ in range(40):
                    lines.append(f"{t:.3f},{ft_ms:.3f},{cpu_ms:.3f},{gpu_ms:.3f}")
                    t += ft_ms
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            for sc in ("sunlit-noon", "golden-dusk", "night-clear", "storm-rain"):
                write_pm_csv(bdir / f"{sc}_presentmon.csv", 48.0, 47.0, 37.5)
                write_pm_csv(hdir / f"{sc}_presentmon.csv", 58.0, 57.0, 38.5)

            (bdir / "play.log").write_text(
                "\n".join([
                    "2026-12-08T02:35:00Z INFO larp_gpu::host: 50.0 fps, 20.0 ms/frame (0.5 ms preparing: copies 0.0 ms 0.0 MB; 1.0 ms on the GPU; 0.0 ms copying back 0.0 MB), 1 draws/frame; dropped per frame: 0 without a host pipeline (10 being made), 0 indirect executions; busy",
                    "2026-12-08T02:35:00Z INFO larp_gpu::host:   card memory, the system's count: the card's own in use 800 MB of a budget of 11228 MB, the PC's shared with the card in use 400 MB of 77816 MB",
                    "2026-12-08T02:36:00Z INFO larp_gpu::pipeline::make: pipelines: every queued one is made, the title gets its input made=100 created_without_blob=0 shader_cache_hits=100 shader_cache_misses=0",
                    "2026-12-08T02:36:10Z INFO larp_gpu::host: 20.5 fps, 48.8 ms/frame (7.5 ms preparing: copies 2.1 ms 12.0 MB; 37.5 ms on the GPU; 0.4 ms copying back 1.0 MB), 4200 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions; busy",
                    "2026-12-08T02:36:10Z INFO larp_gpu::host:   card memory, the system's count: the card's own in use 8200 MB of a budget of 11228 MB, the PC's shared with the card in use 1140 MB of 77816 MB",
                    "2026-12-08T02:36:10Z INFO larp_gpu::shadow: memory: process 10300 MB private and resident; host copies of title memory 10 alive 200 MB; placed textures kept 50; snapshot buffers kept 4 MB; submissions started and not finished 1; objects waiting for one to finish 0",
                ]) + "\n",
                encoding="utf-8",
            )
            (hdir / "play.log").write_text(
                "\n".join([
                    "2026-12-08T02:40:00Z INFO larp_gpu::host: 50.0 fps, 20.0 ms/frame (0.5 ms preparing: copies 0.0 ms 0.0 MB; 1.0 ms on the GPU; 0.0 ms copying back 0.0 MB), 1 draws/frame; dropped per frame: 0 without a host pipeline (10 being made), 0 indirect executions; busy",
                    "2026-12-08T02:40:00Z INFO larp_gpu::host:   card memory, the system's count: the card's own in use 800 MB of a budget of 11228 MB, the PC's shared with the card in use 450 MB of 77816 MB",
                    "2026-12-08T02:40:10Z INFO larp_gpu::pipeline::make: pipelines: every queued one is made, the title gets its input made=100 created_without_blob=2 shader_cache_hits=99 shader_cache_misses=1",
                    "2026-12-08T02:40:20Z INFO larp_gpu::host: 17.2 fps, 58.1 ms/frame (10.3 ms preparing: copies 4.0 ms 18.0 MB; 38.5 ms on the GPU; 0.4 ms copying back 1.0 MB), 4200 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions; busy",
                    "2026-12-08T02:40:20Z INFO larp_gpu::host:   card memory, the system's count: the card's own in use 7800 MB of a budget of 11228 MB, the PC's shared with the card in use 1516 MB of 77816 MB",
                    "2026-12-08T02:41:20Z INFO larp_gpu::host: 17.2 fps, 58.1 ms/frame (10.3 ms preparing: copies 4.0 ms 18.0 MB; 38.5 ms on the GPU; 0.4 ms copying back 1.0 MB), 4200 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions; busy",
                    "2026-12-08T02:41:20Z INFO larp_gpu::host:   card memory, the system's count: the card's own in use 7800 MB of a budget of 11228 MB, the PC's shared with the card in use 1556 MB of 77816 MB",
                    "2026-12-08T02:41:20Z INFO larp_gpu::shadow: memory: process 11550 MB private and resident; host copies of title memory 10 alive 200 MB; placed textures kept 50; snapshot buffers kept 4 MB; submissions started and not finished 1; objects waiting for one to finish 15",
                ]) + "\n",
                encoding="utf-8",
            )

            comp = presentmon.compare_runs(bdir, hdir)
            self.assertTrue(comp["ok"])
            self.assertEqual(len(comp["scenes"]), 4)
            pl = comp["play_log"]
            self.assertTrue(pl["present"])
            self.assertAlmostEqual(pl["delta"]["prep_3d_med_ms"], 2.8, places=2)
            # Base non_prep = 47.0 - 7.5 = 39.5; Head non_prep = 57.0 - 10.3 = 46.7 -> delta +7.2
            self.assertAlmostEqual(pl["decomposition"]["base_non_prep_cpu_ms"], 39.5, places=2)
            self.assertAlmostEqual(pl["decomposition"]["head_non_prep_cpu_ms"], 46.7, places=2)
            self.assertAlmostEqual(pl["decomposition"]["delta_non_prep_cpu_ms"], 7.2, places=2)
            codes = {f["code"] for f in pl["flags"]}
            self.assertIn("SHARED_MEM_CREEP", codes)
            self.assertIn("PREP_TIME_REGRESSION", codes)
            self.assertIn("NON_PREP_CPU_REGRESSION", codes)
            self.assertIn("OBJECTS_WAITING_SPIKE", codes)
            self.assertIn("SHADER_CACHE_MISS", codes)
            md = presentmon.format_compare_markdown(comp, base_label="Base", head_label="Head")
            self.assertIn("non_prep_cpu", md)
            self.assertIn("sunlit-noon", md)

    def test_v030_bisect_and_ab_verdict_gating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def mk_run(name: str, ft_ms: float, cpu_ms: float) -> Path:
                d = root / name
                d.mkdir(parents=True, exist_ok=True)
                lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
                for i in range(30):
                    lines.append(f"{i * ft_ms:.3f},{ft_ms:.3f},{cpu_ms:.3f},35.0")
                (d / "presentmon.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
                return d

            base_d = mk_run("c0", 48.0, 46.0)
            runs_map = {
                "c0": str(base_d),
                "c1": str(mk_run("c1", 48.0, 46.2)),
                "c2": str(mk_run("c2", 58.0, 56.0)),
                "c3": str(mk_run("c3", 59.0, 57.0)),
                "c4": str(mk_run("c4", 60.0, 58.0)),
            }

            ab_keep = bisect.run_ab_compare(base_d, runs_map["c1"])
            self.assertEqual(ab_keep["verdict"]["verdict"], "KEEP")
            ab_hold = bisect.run_ab_compare(base_d, runs_map["c2"], out_dir=root / "ab_out")
            self.assertEqual(ab_hold["verdict"]["verdict"], "HOLD")
            self.assertTrue((root / "ab_out" / "ab_verdict.json").is_file())

            res = bisect.bisect_builds(
                ["c0", "c1", "c2", "c3", "c4"],
                baseline_run=base_d,
                runs_map=runs_map,
                out_dir=root / "bi_out",
            )
            self.assertEqual(res["status"], "ISOLATED")
            self.assertEqual(res["last_good"], "c1")
            self.assertEqual(res["first_bad"], "c2")
            self.assertTrue((root / "bi_out" / "bisect_verdict.json").is_file())

    def test_v030_visual_diff_4x_nn_and_pr_package(self) -> None:
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "base_run"
            hdir = root / "head_run"
            (bdir / "captures").mkdir(parents=True)
            (hdir / "captures").mkdir(parents=True)

            base_arr = np.full((240, 320, 3), 60, dtype=np.uint8)
            head_arr = base_arr.copy()
            head_arr[80:120, 140:180, 0] = 220
            b_img = bdir / "captures" / "frame-001.png"
            h_img = hdir / "captures" / "frame-001.png"
            Image.fromarray(base_arr, mode="RGB").save(b_img)
            Image.fromarray(head_arr, mode="RGB").save(h_img)

            same_m = visual_diff.compute_image_metrics(b_img, b_img)
            self.assertAlmostEqual(same_m["ssim"], 1.0, places=5)
            self.assertEqual(same_m["psnr_db"], 99.99)

            out_crop = root / "diff_4x.png"
            crop_res = visual_diff.render_zoomed_diff_crop(b_img, h_img, out_crop, crop_size=64, zoom=4)
            self.assertTrue(crop_res["ok"])
            self.assertLess(crop_res["metrics"]["ssim"], 1.0)
            with Image.open(out_crop) as im:
                self.assertEqual(im.size[0], 3 * 64 * 4 + 4 * 12)

            fake_repo = root / "fake_git_repo"
            (fake_repo / ".git").mkdir(parents=True)
            with self.assertRaises(ValueError):
                visual_diff.package_pr_evidence(bdir, hdir, fake_repo / "bad-pr-ev")

            ev = visual_diff.package_pr_evidence(bdir, hdir, root / "pr_ev", title="Test PR Evidence")
            self.assertTrue(ev["ok"])
            self.assertEqual(ev["crop_count"], 1)
            self.assertTrue((root / "pr_ev" / "PR_EVIDENCE.md").is_file())

    def test_v030_pr_watch_workers_mcp_and_dashboard(self) -> None:
        import numpy as np
        from PIL import Image

        def fake_gh(args: list[str]) -> str:
            if args[:2] == ["api", "user"]:
                return "testuser"
            if args[:2] == ["pr", "view"]:
                num = int(args[2])
                if num == 10:
                    return json.dumps({
                        "number": 10, "title": "PR 10", "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
                        "mergeable": "MERGEABLE", "updatedAt": "2026-12-08T02:00:00Z", "url": "https://example.invalid/10",
                        "comments": [{"author": {"login": "testuser"}, "createdAt": "2026-12-08T01:00:00Z", "body": "updated"}],
                        "reviews": [{"author": {"login": "reviewer"}, "state": "CHANGES_REQUESTED", "submittedAt": "2026-12-08T02:00:00Z", "body": "fix nit"}],
                    })
                return json.dumps({
                    "number": 11, "title": "PR 11", "state": "CLOSED", "reviewDecision": "",
                    "mergeable": "UNKNOWN", "updatedAt": "2026-12-08T04:00:00Z", "url": "https://example.invalid/11",
                    "comments": [
                        {"author": {"login": "testuser"}, "createdAt": "2026-12-08T01:00:00Z", "body": "audit"},
                        {"author": {"login": "other"}, "createdAt": "2026-12-08T04:00:00Z", "body": "reopen please"},
                    ],
                    "reviews": [],
                })
            return "[]"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pw = pr_watch.check_pr_watch(
                repo="example/repo",
                items=[{"kind": "pr", "number": 10}, {"kind": "pr", "number": 11}],
                state_path=root / "pw.json",
                run_gh_fn=fake_gh,
            )
            self.assertEqual(pw["attention_count"], 2)
            self.assertIn("CHANGES_REQUESTED", pw["items"][1]["reasons"] + pw["items"][0]["reasons"])

            wpath = root / "workers.json"
            wpath.write_text(json.dumps({
                "workers": {
                    "gpu0": {"kind": "local_gpu", "adapter": "0", "capabilities": ["non_dxr", "fsr"]},
                    "offload1": {"kind": "ssh_offload", "ssh_host": "buildbox", "capabilities": ["cargo_xwin"]},
                }
            }), encoding="utf-8")
            wl = workers.load_workers(wpath)
            self.assertEqual(len(wl["workers"]), 2)
            self.assertFalse(wl["workers"][1]["allow_game_run"])

            # MCP stdio JSON-RPC checks (12 tools in 8..12)
            init_resp = mcp_server.handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], "0.4.3")
            list_resp = mcp_server.handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertGreaterEqual(len(tool_names), 8)
            self.assertLessEqual(len(tool_names), 12)
            self.assertEqual(len(tool_names), 12)
            call_resp = mcp_server.handle_rpc_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "larp_qa_health", "arguments": {"workers_file": str(wpath)}},
            })
            self.assertFalse(call_resp["result"]["isError"])
            health_data = json.loads(call_resp["result"]["content"][0]["text"])
            self.assertEqual(health_data["tool_count"], 12)

            # BenchCtrlV2 camera_settled + streaming_idle bits & warp_to_waypoint
            import struct
            raw = bytearray(copilot._BENCH_V2_SIZE)
            struct.pack_into(
                copilot._BENCH_V2_FMT, raw, 0,
                copilot.BENCH_CTRL_MAGIC, 2, 5, (1 << 6) | (1 << 7) | (1 << 8), 1, 1,
                0x1000, 10, 20, 30,
                1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, -1.0, 0.0, 0.0,
                1.0, 2.0, 3.0, 1.0, 0.1, 1000.0, 60.0, 1.77,
                100, 200, 0, 0, 2, 250, 1.0, 2.0, 3.0, 0.0, 43200.0, 1,
            )
            parsed = copilot.parse_bench_ctrl_v2(bytes(raw))
            self.assertTrue(parsed["offsets_verified"])
            self.assertTrue(parsed["camera_settled"])
            self.assertTrue(parsed["streaming_idle"])

            croot = root / "copilot"
            ddir = root / "data"
            copilot.save_waypoint("vista", croot, cam_pos=[12.0, -34.0, 5.5], yaw_deg=90.0, time_of_day="18:30")
            wres = copilot.warp_to_waypoint("vista", croot, ddir, weather="CLEAR")
            self.assertTrue(wres["ok"])
            self.assertIn("teleport = 12.0000,-34.0000,5.5000,90.000", (ddir / "bench_mod.ini").read_text(encoding="utf-8"))

            # New dashboard GET/POST endpoints
            broot = root / "builds"
            for rname, val in (("run-a", 40), ("run-b", 200)):
                rdir = broot / "b1" / "runs" / rname
                (rdir / "captures").mkdir(parents=True)
                (rdir / "presentmon.csv").write_text("CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,20.0,6.0,14.0\n20.0,20.0,6.0,14.0\n", encoding="utf-8")
                arr = np.full((64, 64, 3), val, dtype=np.uint8)
                Image.fromarray(arr, mode="RGB").save(rdir / "captures" / "frame-001.png")

            srv = dash_server.make_server(broot, copilot_dir=croot, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/visual-diff?base_build=b1&base_run=run-a&head_build=b1&head_run=run-b", timeout=5) as vd_res:
                    vd_json = json.loads(vd_res.read().decode("utf-8"))
                    self.assertTrue(vd_json["ok"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/visual-diff/image?base_build=b1&base_run=run-a&head_build=b1&head_run=run-b&zoom=4", timeout=5) as img_res:
                    self.assertEqual(img_res.read(8), b"\x89PNG\r\n\x1a\n")
                req_pkg = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/pr-package",
                    data=json.dumps({"base_build": "b1", "base_run": "run-a", "head_build": "b1", "head_run": "run-b", "name": "bundle1"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_pkg, timeout=5) as pkg_res:
                    pkg_json = json.loads(pkg_res.read().decode("utf-8"))
                    self.assertTrue(pkg_json["ok"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v031_workflow_and_diagnostics(self) -> None:
        from PIL import Image
        import numpy as np
        from larp_qa import ops_summary

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            croot = root / "copilot"
            broot = root / "builds"

            # 1. passes_now auto-detects <scene>/captures/ and writes both triggers
            scene_dir = croot / "sunlit-noon"
            cap_dir = scene_dir / "captures"
            cap_dir.mkdir(parents=True)
            res_pn = copilot.trigger_passes_now(scene_dir)
            self.assertTrue(res_pn["ok"])
            self.assertTrue(res_pn["auto_detected_captures"])
            self.assertTrue((cap_dir / "passes_now").is_file())
            self.assertTrue((scene_dir / "passes_now").is_file())

            # Verify HTTP POST /api/copilot/passes-now on ephemeral port=0
            broot.mkdir(parents=True, exist_ok=True)
            srv = dash_server.make_server(broot, copilot_dir=croot, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req_pn = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/copilot/passes-now",
                    data=json.dumps({"scene": "sunlit-noon"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_pn, timeout=5) as pn_resp:
                    pn_json = json.loads(pn_resp.read().decode("utf-8"))
                    self.assertTrue(pn_json["ok"])
                    self.assertTrue(pn_json["auto_detected_captures"])
                    self.assertTrue(pn_json["path"].endswith(str(Path("captures") / "passes_now")))
            finally:
                srv.shutdown()
                srv.server_close()

            # 2. CONTROL_STALE > 2h detection in compare_runs, evaluate_ab_verdict, and Markdown
            old_run = broot / "b1" / "runs" / "ctrl-old"
            new_run = broot / "b1" / "runs" / "cand-new"
            fresh_ctrl = broot / "b1" / "runs" / "ctrl-fresh"
            for rdir, ts in (
                (old_run, "2026-12-08T01:00:00Z"),
                (fresh_ctrl, "2026-12-08T05:30:00Z"),
                (new_run, "2026-12-08T06:00:00Z"),
            ):
                rdir.mkdir(parents=True)
                (rdir / "presentmon.csv").write_text(
                    "CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,16.0,6.0,12.0\n16.0,16.0,6.0,12.0\n",
                    encoding="utf-8",
                )
                (rdir / "batch_4scene_summary.json").write_text(
                    json.dumps({"ok": True, "timestamp_utc": ts}),
                    encoding="utf-8",
                )

            comp_stale = presentmon.compare_runs(old_run, new_run, stale_control_hours=2.0)
            self.assertEqual(comp_stale["control_age_hours"], 5.0)
            self.assertEqual([w["code"] for w in comp_stale["warnings"]], ["CONTROL_STALE"])
            verdict_stale = bisect.evaluate_ab_verdict(comp_stale)
            self.assertEqual([w["code"] for w in verdict_stale["warnings"]], ["CONTROL_STALE"])
            md_stale = presentmon.format_compare_markdown(comp_stale)
            self.assertIn("CONTROL_STALE", md_stale)

            comp_fresh = presentmon.compare_runs(fresh_ctrl, new_run, stale_control_hours=2.0)
            self.assertEqual(comp_fresh["control_age_hours"], 0.5)
            self.assertEqual(comp_fresh["warnings"], [])

            # 3. bisect interleaved control pairing + commit_range provenance
            calls: list[str] = []

            def fake_runner(
                cmd: str,
                *,
                label: str,
                commit: str,
                seal_dir: Path | None,
                out_dir: Path,
                adapter: str | None = None,
                worker: str | None = None,
            ) -> Path:
                calls.append(f"{label}:{commit}")
                out_dir.mkdir(parents=True, exist_ok=True)
                ft = "25.0" if commit == "c2" else "16.0"
                (out_dir / "presentmon.csv").write_text(
                    f"CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,{ft},6.0,12.0\n20.0,{ft},6.0,12.0\n",
                    encoding="utf-8",
                )
                (out_dir / "batch_4scene_summary.json").write_text(
                    json.dumps({"ok": True, "timestamp_utc": "2026-12-08T06:00:00Z"}),
                    encoding="utf-8",
                )
                return out_dir

            bi = bisect.bisect_builds(
                ["c1", "c2"],
                baseline_run=fresh_ctrl,
                out_dir=root / "bisect_out",
                interleaved=True,
                runner_fn=fake_runner,
            )
            self.assertTrue(bi["ok"])
            self.assertTrue(bi["interleaved"])
            self.assertEqual(bi["first_bad"], "c2")
            self.assertIn("ctrl_c2:baseline", calls)
            self.assertTrue(all("control_dir" in s for s in bi["steps"]))

            # 4. ops_summary <200 KB compact manifest + triage integration
            ops_file = new_run / "frame-001-ops.txt"
            lines = [f"DrawIndexedInstanced(3, 1, 0, 0, 0) fmt=DXGI_FORMAT_R11G11B10_FLOAT hash={i:016x}" for i in range(400)]
            lines.extend([
                "Dispatch(16, 16, 1) hash=aaaaaaaaaaaaaaaa",
                "DispatchRays(8, 8, 1) hash=bbbbbbbbbbbbbbbb",
                "ResourceBarrier(1)",
                "CopyBufferRegion()",
            ])
            ops_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            ops_res = ops_summary.summarize_ops_log(ops_file, out_json=new_run / "ops_summary.json", max_bytes=4096)
            self.assertTrue(ops_res["ok"])
            self.assertLess(ops_res["summary_bytes"], 4096)
            self.assertEqual(ops_res["counts"]["draws"], 400)
            self.assertEqual(ops_res["counts"]["dispatch_rays"], 1)
            tri = triage.triage_run(new_run)
            self.assertIsNotNone(tri["ops_summary"])
            self.assertEqual(tri["ops_summary"]["counts"]["draws"], 400)

            # 5. log_metrics --features diagnostics + epoch_mismatch_fallbacks
            b_log_dir = root / "log_b"
            h_log_dir = root / "log_h"
            b_log_dir.mkdir()
            h_log_dir.mkdir()
            (b_log_dir / "play.log").write_text(
                "2026-12-08T05:00:00Z 60.0 fps, 16.0 ms/frame (2.0 ms preparing: copies 0.2 ms 1 MB; 1.0 ms on the GPU; 0.1 ms copying back 0 MB), 500 draws/frame; dropped per frame: 0.0 without a host pipeline (0 being made), 0 indirect executions\n"
                "diagnostics: scene_graph=1.10ms upload=0.40ms submit=0.50ms\n",
                encoding="utf-8",
            )
            (h_log_dir / "play.log").write_text(
                "2026-12-08T05:05:00Z 58.0 fps, 17.2 ms/frame (2.2 ms preparing: copies 0.2 ms 1 MB; 1.0 ms on the GPU; 0.1 ms copying back 0 MB), 500 draws/frame; dropped per frame: 0.0 without a host pipeline (0 being made), 0 indirect executions\n"
                "diagnostics: scene_graph=2.30ms upload=0.45ms submit=0.55ms\n"
                "WARN pipeline epoch mismatch -> fallback to full compile\n"
                "WARN pipeline epoch mismatch -> fallback to full compile\n",
                encoding="utf-8",
            )
            pl_cmp = log_metrics.compare_play_logs(
                log_metrics.parse_play_log(b_log_dir),
                log_metrics.parse_play_log(h_log_dir),
            )
            self.assertEqual(pl_cmp["diagnostics"]["head"]["epoch_mismatch_fallbacks"], 2)
            self.assertEqual(pl_cmp["delta"]["epoch_mismatch_fallbacks"], 2)
            self.assertEqual(pl_cmp["diagnostics"]["timings_delta_ms"]["scene_graph"], 1.2)
            self.assertIn("EPOCH_MISMATCH_FALLBACK", [f["code"] for f in pl_cmp["flags"]])

            # Keep numpy/PIL imported cleanly for synthetic capture helper checks
            _ = (Image, np)

    def test_v032_copy_lint_and_external_rules_schema(self) -> None:
        from larp_qa import voice_lint

        # Built-in detectors catch AI slop without false-triggering clean PR copy
        clean_pr = "Added PresentMon compare JSON export and 19 passing tests.\nSee `foo_bar.rs` and `--from-s 60`.\n"
        res_clean = voice_lint.lint_text(clean_pr, profile="pr_and_dev")
        self.assertTrue(res_clean["ok"])
        self.assertEqual(res_clean["issue_count"], 0)

        sloppy = (
            "Great question! Not just a patch — it's a seamless upgrade — really!\n"
            "- **Highlight:** Let us delve into robust synergy.\n"
        )
        res_slop = voice_lint.lint_text(sloppy, profile="pr_and_dev")
        self.assertFalse(res_slop["ok"])
        cats = set(res_slop["counts_by_category"])
        self.assertTrue({"em_dash_spam", "colon_bold_bullet_wall", "contrast_cliche", "ai_buzzword", "filler_opener"}.issubset(cats))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rules_file = root / "rules.json"
            rules_file.write_text(json.dumps({
                "schema_version": 1,
                "profiles": {
                    "discord_player": {"max_chars": 80, "jargon_firewall": True, "require_au_english": False},
                    "obsidian_brand": {"max_chars": None, "jargon_firewall": False, "require_au_english": True},
                },
                "buzzwords": [{"word": "synergy", "replacement": "fit"}],
                "filler_phrases": [{"phrase": "Bottom line:", "replacement": ""}],
                "us_to_au_spellings": {"color": "colour"},
                "banned_scale_claims": [{"pattern": "99\\.99%\\s*uptime", "reason": "unverified"}],
            }), encoding="utf-8")

            bad_discord = root / "chat.txt"
            bad_discord.write_text("Bottom line: check host_config.rs and SOME_FLAG_VAR; synergy across more than eighty chars here!", encoding="utf-8")
            res_ext = voice_lint.lint_file(bad_discord, profile="discord_player", rules_path=rules_file)
            self.assertFalse(res_ext["ok"])
            ext_cats = set(res_ext["counts_by_category"])
            self.assertTrue({"filler_opener", "jargon_firewall", "max_chars_exceeded", "ai_buzzword"}.issubset(ext_cats))

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["copy-lint", "--text", "Clean release notes.", "--profile", "pr_and_dev", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            mcp_res = mcp_server.handle_rpc_request({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "larp_qa_copy_lint",
                    "arguments": {"text": "Custom color themes with 99.99% uptime.", "profile": "obsidian_brand", "rules_path": str(rules_file)},
                },
            })
            self.assertFalse(mcp_res["result"]["isError"])
            mcp_json = json.loads(mcp_res["result"]["content"][0]["text"])
            self.assertFalse(mcp_json["ok"])
            self.assertIn("au_spelling", mcp_json["counts_by_category"])
            self.assertIn("banned_scale_claim", mcp_json["counts_by_category"])

    def test_v033_wave11_passes_dedup_sendprep_override_and_dwm_etw(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. passes_now deduplicates targets (unique paths list)
            cap_dir = root / "sceneA" / "captures"
            cap_dir.mkdir(parents=True)
            res_sub = copilot.trigger_passes_now(cap_dir)
            self.assertEqual(len(res_sub["paths"]), 1)
            res_parent = copilot.trigger_passes_now(root / "sceneA")
            self.assertTrue(res_parent["auto_detected_captures"])
            self.assertEqual(len(res_parent["paths"]), 2)
            self.assertEqual(len(set(res_parent["paths"])), 2)

            # 2. sendprep net-frame-win overlap rule: PASS (KEEP) when p95 <= base & all scenes win >= 2x
            comp_win = {
                "ok": True,
                "base": {"fps_mean": 40.0, "ft_p50_ms": 25.0, "cpu_busy_med_ms": 12.0, "gpu_busy_med_ms": 20.0},
                "head": {"fps_mean": 47.0, "ft_p50_ms": 21.0, "cpu_busy_med_ms": 12.5, "gpu_busy_med_ms": 18.8},
                "delta": {"ft_p50_ms": -4.0, "cpu_busy_med_ms": 0.5, "gpu_busy_med_ms": -1.2},
                "scenes": {
                    "s1": {"delta": {"ft_p50_ms": -3.5, "gpu_busy_med_ms": -1.1}},
                    "s2": {"delta": {"ft_p50_ms": -4.2, "gpu_busy_med_ms": -1.3}},
                },
                "play_log": {
                    "base": {"frame_3d": {"prep_3d_med_ms": 6.0, "prep_3d_p95_ms": 10.0}, "pipelines": {"shader_cache_misses": 0}},
                    "head": {"frame_3d": {"prep_3d_med_ms": 6.7, "prep_3d_p95_ms": 8.2}, "pipelines": {"shader_cache_misses": 0}},
                    "delta": {"prep_3d_med_ms": 0.7, "shared_3d_med_mb": 0.0, "shared_max_mb": 0.0},
                    "decomposition": {"delta_non_prep_cpu_ms": -0.2},
                },
                "warnings": [],
            }
            v_win = bisect.evaluate_ab_verdict(comp_win)
            self.assertEqual(v_win["verdict"], "KEEP")
            self.assertFalse(v_win["hold"])
            self.assertIn("PREP_OVERLAP_NET_WIN", [w["code"] for w in v_win["warnings"]])

            # Negative: prep_3d_p95 regresses -> still HOLD
            comp_reg_p95 = json.loads(json.dumps(comp_win))
            comp_reg_p95["play_log"]["head"]["frame_3d"]["prep_3d_p95_ms"] = 12.5
            v_hold = bisect.evaluate_ab_verdict(comp_reg_p95)
            self.assertEqual(v_hold["verdict"], "HOLD")
            self.assertTrue(v_hold["hold"])

            # 3. DWM_ETW_SLEEP_GAPS warning when PresentMon shows ETW coalesced gaps while play.log is steady
            b_run = root / "dwm_base"
            h_run = root / "dwm_head"
            b_run.mkdir()
            h_run.mkdir()
            clean_csv = "CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,16.0,5.0,12.0\n16.0,16.0,5.0,12.0\n"
            coalesced_csv = (
                "CPUStartTime,FrameTime,CPUBusy,GPUBusy\n"
                "0.0,260.0,5.0,12.0\n260.0,260.0,5.0,12.0\n520.0,260.0,5.0,12.0\n780.0,980.0,5.0,12.0\n"
            )
            steady_log = (
                "2026-12-08T08:00:00Z 45.0 fps, 22.2 ms/frame (3.0 ms preparing: copies 0.2 ms 1 MB; 1.0 ms on the GPU; 0.1 ms copying back 0 MB), 500 draws/frame; dropped per frame: 0.0 without a host pipeline (0 being made), 0 indirect executions\n"
                "2026-12-08T08:00:01Z 45.0 fps, 22.2 ms/frame (3.0 ms preparing: copies 0.2 ms 1 MB; 1.0 ms on the GPU; 0.1 ms copying back 0 MB), 500 draws/frame; dropped per frame: 0.0 without a host pipeline (0 being made), 0 indirect executions\n"
            )
            (b_run / "presentmon.csv").write_text(clean_csv, encoding="utf-8")
            (h_run / "presentmon.csv").write_text(coalesced_csv, encoding="utf-8")
            (b_run / "play.log").write_text(steady_log, encoding="utf-8")
            (h_run / "play.log").write_text(steady_log, encoding="utf-8")
            comp_dwm = presentmon.compare_runs(b_run, h_run)
            dwm_warns = [w for w in comp_dwm["warnings"] if w["code"] == "DWM_ETW_SLEEP_GAPS"]
            self.assertEqual(len(dwm_warns), 1)
            self.assertEqual(dwm_warns[0]["side"], "head")
            self.assertIn("DWM_ETW_SLEEP_GAPS", presentmon.format_compare_markdown(comp_dwm))

    def test_v034_m54_shared_split_and_wake_lock(self) -> None:
        base_comp = {
            "ok": True,
            "base": {"fps_mean": 40.0, "ft_p50_ms": 25.0, "cpu_busy_med_ms": 10.0, "gpu_busy_med_ms": 20.0},
            "head": {"fps_mean": 41.0, "ft_p50_ms": 24.5, "cpu_busy_med_ms": 10.0, "gpu_busy_med_ms": 19.8},
            "delta": {"ft_p50_ms": -0.5, "cpu_busy_med_ms": 0.0, "gpu_busy_med_ms": -0.2},
            "scenes": {},
            "play_log": {
                "base": {"frame_3d": {"prep_3d_med_ms": 5.0}, "pipelines": {"shader_cache_misses": 0}},
                "head": {"frame_3d": {"prep_3d_med_ms": 5.0}, "pipelines": {"shader_cache_misses": 0}},
                "delta": {"prep_3d_med_ms": 0.0, "shared_3d_med_mb": 4.0, "shared_max_mb": 128.0},
                "decomposition": {"delta_non_prep_cpu_ms": 0.0},
            },
            "warnings": [],
        }
        v_peak_only = bisect.evaluate_ab_verdict(base_comp)
        self.assertEqual(v_peak_only["verdict"], "KEEP")
        self.assertIn("SHARED_PEAK_SPIKE_ONLY", [w["code"] for w in v_peak_only["warnings"]])

        steady_bad = json.loads(json.dumps(base_comp))
        steady_bad["play_log"]["delta"]["shared_3d_med_mb"] = 80.0
        self.assertEqual(bisect.evaluate_ab_verdict(steady_bad)["verdict"], "HOLD")

        peak_extreme = json.loads(json.dumps(base_comp))
        peak_extreme["play_log"]["delta"]["shared_max_mb"] = 300.0
        self.assertEqual(bisect.evaluate_ab_verdict(peak_extreme)["verdict"], "HOLD")

        # Display wake lock acquires 0x80000003 on entry and resets to 0x80000000 on exit
        exec_states: list[int] = []

        def fake_set_state(flags: int) -> int:
            exec_states.append(flags)
            return flags

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_pose = {
                "attached": True,
                "offsets_verified": True,
                "applied_seq": 999,
                "stream_starved": 0,
                "cam_back": [0.0, 1.0, 0.0],
                "cam_pos": [0.0, 0.0, 5.0],
                "dominant_cam_kind": 1,
            }
            batch = copilot.run_tier2_4scene_batch(
                "wakelock-test",
                root / "data",
                root / "copilot",
                scenes=[{"name": "s1", "time_of_day": "12:00", "weather": "clear"}],
                settle_s=1.0,
                capture_s=3.0,
                idle_orbit_guard=False,
                keep_awake=True,
                read_pose_fn=lambda: fake_pose,
                find_proc_fn=lambda _: None,
                presentmon_exe_fn=lambda: None,
                sleep_fn=lambda _: None,
                set_exec_state_fn=fake_set_state,
            )
            self.assertTrue(batch["ok"])
            self.assertTrue(batch["wake_lock"])
            self.assertEqual(exec_states, [0x80000003, 0x80000000])

    def test_v035_linux_posix_guards_and_scrub_home_path(self) -> None:
        from unittest import mock

        bad_linux_path = "/home/" + "alice/Github/larp-qa-command-center"
        v_bad = scrub.scrub_text(bad_linux_path)
        self.assertEqual([v["rule"] for v in v_bad], ["linux_home_path"])

        self.assertEqual(scrub.scrub_text("/home/<user>/Github/repo"), [])
        self.assertEqual(scrub.scrub_text("/home/user/repo"), [])

        with mock.patch.object(copilot.os, "name", "posix"):
            self.assertIsNone(copilot.find_running_larp())
            self.assertEqual(copilot.read_bench_pose(), {"attached": False})
        if copilot.os.name == "nt":
            self.assertIn("creationflags", copilot._SUBPROC_WIN_KWARGS)
        else:
            self.assertEqual(copilot._SUBPROC_WIN_KWARGS, {})

    def test_mangohud_csv_ingestion_and_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Standard MangoHud CSV with 2-line metadata header + nanosecond elapsed
            mh_dir = root / "mh_meta_run"
            mh_dir.mkdir()
            mh_file = mh_dir / "game_2026-12-08_21-00-00.csv"
            mh_summary = mh_dir / "game_2026-12-08_21-00-00_summary.csv"
            mh_summary.write_text("0.1% low,1% low,avg,max,min\n20,30,50,60,10\n", encoding="utf-8")

            lines = [
                "os,cpu,gpu,ram,kernel,driver,cpuscheduler",
                'CachyOS Linux,"AMD Ryzen 7 7800X3D, 8-Core",NVIDIA GeForce RTX 3080,32853864,6.12.1,NVIDIA 620.85.02,scx_lavd',
                "fps,frametime,cpu_load,gpu_load,cpu_temp,gpu_temp,elapsed",
            ]
            elapsed_ns = 0
            for i in range(60):
                ft = 200.0 if i == 30 else 20.0
                elapsed_ns += int(ft * 1_000_000)
                lines.append(f"{1000.0 / ft:.2f},{ft:.2f},35.0,92.0,61,67,{elapsed_ns}")
            mh_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            self.assertTrue(presentmon.is_mangohud_csv(mh_file))
            meta = presentmon.parse_mangohud_metadata(mh_file)
            self.assertEqual(meta["os"], "CachyOS Linux")
            self.assertEqual(meta["cpu"], "AMD Ryzen 7 7800X3D, 8-Core")
            self.assertEqual(meta["cpuscheduler"], "scx_lavd")

            # Auto-discovery skips *_summary.csv and finds game_*.csv
            self.assertEqual(presentmon.find_presentmon_csv(mh_dir), mh_file)

            rows = presentmon.load_presentmon_csv(mh_dir)
            self.assertEqual(len(rows), 60)
            self.assertEqual(rows[0]["s"], 0.0)
            self.assertAlmostEqual(float(rows[-1]["s"]), 1.36, places=2)
            self.assertIsNone(rows[0]["cpu"])
            self.assertIsNone(rows[0]["gpu"])

            summary = presentmon.summarize_run(mh_dir)
            self.assertEqual(summary["frames"], 60)
            self.assertEqual(summary["stalls_150ms"], 1)
            self.assertEqual(summary["stalls_250ms"], 0)
            self.assertIsNone(summary["cpu_busy_med_ms"])
            self.assertIsNone(summary["gpu_busy_med_ms"])
            self.assertIsNone(summary["gpu_bound_pct"])
            self.assertAlmostEqual(float(summary["ft_p50_ms"]), 20.0, places=2)
            self.assertAlmostEqual(float(summary["ft_max_ms"]), 200.0, places=2)

            # 2. MangoHud CSV WITHOUT 2-line metadata block (no elapsed -> cumulative frametime s)
            mh_nometa_dir = root / "mh_nometa_run"
            mh_nometa_dir.mkdir()
            mh_nometa = mh_nometa_dir / "mangohud.csv"
            nometa_lines = ["fps,frametime,cpu_load,gpu_load"]
            for _ in range(100):
                nometa_lines.append("100.0,10.0,22.0,78.0")
            mh_nometa.write_text("\n".join(nometa_lines) + "\n", encoding="utf-8")

            self.assertTrue(presentmon.is_mangohud_csv(mh_nometa))
            self.assertEqual(presentmon.parse_mangohud_metadata(mh_nometa), {})
            win_sum = presentmon.summarize_run(mh_nometa_dir, from_s=0.5)
            self.assertEqual(win_sum["frames"], 50)
            self.assertAlmostEqual(float(win_sum["fps_mean"]), 100.0, places=2)

            # 3. Edge cases: BOM, v1 prefix, whitespace, invalid/zero/NaN rows, truncated row, fps-only
            edge_csv = root / "edge_mangohud.csv"
            edge_csv.write_text(
                "\ufeffv1\n"
                "os,cpu,gpu,ram,kernel,driver,cpuscheduler\n"
                "Linux,CPU,GPU,16000,6.12,Mesa,eevdf\n"
                "\n"
                " fps , frametime , cpu_load , gpu_load \n"
                "0,0,0,0\n"
                "60.0,16.67,30.0,80.0\n"
                "bad,nan,10,20\n"
                "inf,inf,10,20\n"
                "40.0,25.0\n"
                "50.0,-5.0,10,10\n",
                encoding="utf-8",
            )
            edge_rows = presentmon.load_presentmon_csv(edge_csv)
            self.assertEqual(len(edge_rows), 2)
            self.assertAlmostEqual(float(edge_rows[0]["ft"]), 16.67, places=2)
            self.assertAlmostEqual(float(edge_rows[1]["ft"]), 25.0, places=2)

            fps_only = root / "fps_only.csv"
            fps_only.write_text("fps,cpu_load,gpu_load\n50.0,20,70\n0,10,10\n25.0,30,80\n", encoding="utf-8")
            self.assertTrue(presentmon.is_mangohud_csv(fps_only))
            fps_rows = presentmon.load_presentmon_csv(fps_only)
            self.assertEqual(len(fps_rows), 2)
            self.assertAlmostEqual(float(fps_rows[0]["ft"]), 20.0, places=2)
            self.assertAlmostEqual(float(fps_rows[1]["ft"]), 40.0, places=2)

            empty_mh = root / "empty_mh.csv"
            empty_mh.write_text(
                "os,cpu,gpu,ram,kernel,driver,cpuscheduler\n"
                "Linux,CPU,GPU,16000,6.12,NVIDIA,eevdf\n"
                "fps,frametime,cpu_load,gpu_load\n",
                encoding="utf-8",
            )
            self.assertEqual(presentmon.load_presentmon_csv(empty_mh), [])
            self.assertEqual(presentmon.summarize_run(empty_mh)["frames"], 0)

            generic_csv_dir = root / "generic_only"
            generic_csv_dir.mkdir()
            generic_csv = generic_csv_dir / "notes.csv"
            generic_csv.write_text("col_a,col_b,col_c\n1,2,3\n", encoding="utf-8")
            self.assertFalse(presentmon.is_mangohud_csv(generic_csv))
            with self.assertRaises(FileNotFoundError):
                presentmon.find_presentmon_csv(generic_csv_dir)

            # 4. Multi-scene *_mangohud.csv discovery & compare_runs + CLI + mixed PresentMon/MangoHud non-regression
            mh_batch = root / "mh_batch"
            mh_batch.mkdir()
            for sname, ft_val in (("sunlit-noon", 20.0), ("night-shoreline", 25.0)):
                (mh_batch / f"{sname}_mangohud.csv").write_text(
                    "fps,frametime,cpu_load,gpu_load\n" + "\n".join(f"{1000.0/ft_val:.1f},{ft_val:.2f},30,80" for _ in range(20)) + "\n",
                    encoding="utf-8",
                )
            batch_sum = presentmon.summarize_run(mh_batch)
            self.assertEqual(batch_sum["scene_count"], 2)
            self.assertEqual(set(batch_sum["scenes"].keys()), {"sunlit-noon", "night-shoreline"})

            # MangoHud vs MangoHud comparison + verdict
            comp_mh = presentmon.compare_runs(mh_dir, mh_nometa_dir)
            self.assertTrue(comp_mh["ok"])
            self.assertGreater(comp_mh["delta"]["fps_mean"], 40.0)
            self.assertIsNone(comp_mh["delta"]["cpu_busy_med_ms"])
            v_mh = bisect.evaluate_ab_verdict(comp_mh)
            self.assertEqual(v_mh["verdict"], "KEEP")
            md_mh = presentmon.format_compare_markdown(comp_mh, base_label="BaseMH", head_label="HeadMH")
            self.assertIn("BaseMH", md_mh)
            self.assertIn("CPUBusy med | n/a | n/a | n/a", md_mh)

            # PresentMon non-regression & mixed PresentMon vs MangoHud comparison
            pm_dir = root / "pm_run"
            pm_dir.mkdir()
            pm_csv = pm_dir / "presentmon.csv"
            pm_lines = ["TimeInSeconds,MsBetweenPresents,MsCPUBusy,MsGPUBusy"]
            for i in range(40):
                pm_lines.append(f"{i * 0.025:.3f},25.0,8.0,21.0")
            pm_csv.write_text("\n".join(pm_lines) + "\n", encoding="utf-8")
            self.assertFalse(presentmon.is_mangohud_csv(pm_csv))
            pm_sum = presentmon.summarize_run(pm_dir)
            self.assertEqual(pm_sum["cpu_busy_med_ms"], 8.0)
            self.assertEqual(pm_sum["gpu_busy_med_ms"], 21.0)
            mixed = presentmon.compare_runs(pm_dir, mh_nometa_dir)
            self.assertTrue(mixed["ok"])
            self.assertEqual(bisect.evaluate_ab_verdict(mixed)["verdict"], "KEEP")

            # CLI bench & compare on MangoHud directory
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["bench", str(mh_dir), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["frames"], 60)

            # Microsecond (1e6) MangoHud elapsed scaling -> exact seconds windowing
            mh_us_csv = root / "us_mangohud.csv"
            us_lines = ["fps,frametime,elapsed"]
            for i in range(40):
                us_lines.append(f"50.0,20.0,{i * 20_000}")
            mh_us_csv.write_text("\n".join(us_lines) + "\n", encoding="utf-8")
            us_rows = presentmon.load_presentmon_csv(mh_us_csv)
            self.assertAlmostEqual(float(us_rows[-1]["s"]), 0.78, places=2)
            self.assertEqual(presentmon.summarize_run(mh_us_csv, from_s=0.4)["frames"], 20)

    def test_v036_lm1_advisor_triage_mangohud_vram_and_flat_builds_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. triage_run ignores benign [advisor] 0x887A0005 advice lines while catching real crashes
            adv_run = root / "adv_run"
            adv_run.mkdir()
            (adv_run / "play.log").write_text(
                "2026-12-08T12:00:00Z INFO larp_gpu::advisor: [advisor] NVIDIA 512 MiB shader heap prevents 0x887A0005 (DXGI_ERROR_DEVICE_REMOVED)\n"
                "2026-12-08T12:00:02Z INFO larp_gpu::host: 50.0 fps, 20.0 ms/frame\n",
                encoding="utf-8",
            )
            tr_adv = triage.triage_run(adv_run)
            self.assertEqual(tr_adv["verdict"], "PASS")
            self.assertEqual(tr_adv["crash_count"], 0)

            real_crash = root / "crash_run"
            real_crash.mkdir()
            (real_crash / "play.log").write_text(
                "2026-12-08T12:00:00Z INFO larp_gpu::advisor: [advisor] clean startup check 0x887A0005\n"
                "2026-12-08T12:01:00Z ERROR larp_gpu::queue: Wait failed with 0x887A0005 (DXGI_ERROR_DEVICE_REMOVED)\n",
                encoding="utf-8",
            )
            tr_crash = triage.triage_run(real_crash)
            self.assertEqual(tr_crash["verdict"], "FAIL")
            self.assertEqual(tr_crash["crash_count"], 1)

            # 2. MangoHud summarize_run populates telemetry_source + mangohud VRAM/RAM/load/temp/power (GiB -> MB normalization)
            mh_dir = root / "mh_vram"
            mh_dir.mkdir()
            (mh_dir / "mangohud.csv").write_text(
                "os,cpu,gpu,ram,kernel,driver,cpuscheduler\n"
                "CachyOS Linux,Ryzen 7 7800X3D,RTX 3080,32853864,6.12.1,NVIDIA 620,scx_lavd\n"
                "fps,frametime,cpu_load,gpu_load,gpu_vram_used,ram_used,gpu_temp,gpu_power,elapsed\n"
                "50.0,20.0,32.0,91.0,6.5,14.0,66,240,1000000000\n"
                "50.0,20.0,34.0,93.0,7.0,15.0,68,260,1020000000\n",
                encoding="utf-8",
            )
            mh_sum = presentmon.summarize_run(mh_dir)
            self.assertEqual(mh_sum["telemetry_source"], "mangohud")
            mh_meta = mh_sum["mangohud"]
            self.assertAlmostEqual(mh_meta["gpu_load_med_pct"], 92.0, places=1)
            self.assertAlmostEqual(mh_meta["cpu_load_med_pct"], 33.0, places=1)
            self.assertAlmostEqual(mh_meta["vram_used_mb_max"], 7168.0, places=1)
            self.assertAlmostEqual(mh_meta["ram_used_mb_max"], 15360.0, places=1)
            self.assertAlmostEqual(mh_meta["gpu_temp_med_c"], 67.0, places=1)
            self.assertAlmostEqual(mh_meta["gpu_power_med_w"], 250.0, places=1)
            self.assertEqual(mh_meta["system_info"]["gpu"], "RTX 3080")

            # PresentMon retains telemetry_source="presentmon" without mangohud block
            pm_dir = root / "pm_clean"
            pm_dir.mkdir()
            (pm_dir / "presentmon.csv").write_text(
                "CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,20.0,5.0,15.0\n20.0,20.0,5.0,15.0\n",
                encoding="utf-8",
            )
            pm_sum = presentmon.summarize_run(pm_dir)
            self.assertEqual(pm_sum["telemetry_source"], "presentmon")
            self.assertNotIn("mangohud", pm_sum)

            # 3. Dashboard flat builds_dir (larp-bin/larp-seal.json + larp-bin/runs/*) discovery & /api/builds
            import hashlib
            flat_dir = root / "larp-bin"
            (flat_dir / "bin").mkdir(parents=True)
            exe_bytes = b"clean-flat-exe"
            exe_path = flat_dir / "bin" / "larp.exe"
            exe_path.write_bytes(exe_bytes)
            sha = hashlib.sha256(exe_bytes).hexdigest()
            (flat_dir / "larp-seal.json").write_text(
                json.dumps({"tag": "flat-build-1", "commit_sha": "abc1234", "executable_sha256": sha}),
                encoding="utf-8",
            )
            run1 = flat_dir / "runs" / "r1"
            run1.mkdir(parents=True)
            (run1 / "play.log").write_text("2026-12-08T12:00:00Z INFO gpu: [advisor] 0x887A0005\n", encoding="utf-8")
            (run1 / "presentmon.csv").write_text("CPUStartTime,FrameTime,CPUBusy,GPUBusy\n0.0,20.0,5.0,15.0\n", encoding="utf-8")

            builds = dash_server.collect_builds(flat_dir)
            self.assertEqual(len(builds), 1)
            self.assertEqual(builds[0]["tag"], "flat-build-1")
            self.assertTrue(builds[0]["ok"])

            runs = dash_server.collect_runs(flat_dir)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["build"], "flat-build-1")
            self.assertEqual(runs[0]["verdict"], "PASS")

    def test_triage_ignores_advisor_0x887a0005_while_catching_runtime_crashes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Startup [advisor] lines mentioning 0x887A0005 / DXGI_ERROR_DEVICE_REMOVED must NOT fail triage
            r_adv = root / "advisor-only"
            r_adv.mkdir()
            (r_adv / "play.log").write_text(
                "\n".join([
                    "nvidia         shader heap: 512 MiB, the driver's default (`larp nv-profile` raises it)",
                    "[advisor] NVIDIA shader heap is at default 512 MiB (can cause 0x887A0005 Device Lost crashes).",
                    "[advisor] Fix once from an Administrator PowerShell: larp.exe nv-profile --mb 2048",
                    "2026-12-08T11:20:59Z WARN larp::advisor: [advisor] Note: DXGI_ERROR_DEVICE_REMOVED breadcrumb_op=31 example.",
                    "2026-12-08T11:21:05Z INFO larp_gpu::host: 60.0 fps, 16.7 ms/frame",
                ]) + "\n",
                encoding="utf-8",
            )
            res_adv = triage.triage_run(r_adv)
            self.assertTrue(res_adv["ok"])
            self.assertEqual(res_adv["verdict"], "PASS")
            self.assertEqual(res_adv["crash_count"], 0)
            self.assertEqual(res_adv["crash_signatures"], [])
            self.assertEqual(res_adv["dred_breadcrumbs"], [])

            # 2. Genuine runtime 0x887A0005 / DXGI_ERROR_DEVICE_REMOVED after [advisor] lines MUST still fail
            r_real = root / "advisor-plus-real-crash"
            r_real.mkdir()
            (r_real / "play.log").write_text(
                "\n".join([
                    "[advisor] NVIDIA shader heap is at default 512 MiB (can cause 0x887A0005 Device Lost crashes).",
                    "2026-12-08T11:25:00Z ERROR larp_gpu::host: Present failed with 0x887A0005 breadcrumb_op=31",
                ]) + "\n",
                encoding="utf-8",
            )
            res_real = triage.triage_run(r_real)
            self.assertFalse(res_real["ok"])
            self.assertEqual(res_real["verdict"], "FAIL")
            self.assertEqual(res_real["crash_count"], 1)
            self.assertEqual(res_real["crash_signatures"], ["0x887A0005"])
            self.assertEqual(res_real["dred_breadcrumbs"][0]["name"], "DISPATCHRAYS")

    def test_v038_phase_split_auto_3d_mangohud_markdown_and_dashboard_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            builds_root = root / "builds"
            bdir = builds_root / "b1"
            hdir = builds_root / "h1"
            b_run = bdir / "runs" / "base_run"
            h_run = hdir / "runs" / "head_run"
            b_run.mkdir(parents=True)
            h_run.mkdir(parents=True)

            # 1. play.log with timestamped boot frames (0..4s) + steady-3D onset at +4.0s
            (b_run / "play.log").write_text(
                "\n".join([
                    "2026-12-08T10:00:00Z INFO app: startup",
                    "2026-12-08T10:00:02Z INFO frame: 60.0 fps, 16.67 ms/frame (1.0 ms preparing: copies 0.1 ms 1 MB; 12.0 ms on the GPU; 0.1 ms copying back 0 MB), 4 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions",
                    "2026-12-08T10:00:04Z INFO frame: 0.82 fps, 1219.5 ms/frame (18.0 ms preparing: copies 1.0 ms 4 MB; 1100.0 ms on the GPU; 0.2 ms copying back 1 MB), 600 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions",
                ]) + "\n",
                encoding="utf-8",
            )
            pl = log_metrics.parse_play_log(b_run)
            self.assertAlmostEqual(pl["samples"]["steady_3d_start_s"], 4.0, places=2)

            # PresentMon CSV matching play.log transition (4s of 60 FPS menu + 6s of heavy 3D)
            def write_pm_phased(csv_p: Path, ft_3d_ms: float) -> None:
                rows = ["CPUStartTimeInSeconds,FrameTime,CPUBusy,GPUBusy"]
                for idx_f in range(80):
                    rows.append(f"{idx_f * 0.05:.4f},16.67,2.0,10.0")
                t = 4.0
                for _ in range(10):
                    rows.append(f"{t:.4f},{ft_3d_ms:.2f},30.0,{ft_3d_ms - 5.0:.2f}")
                    t += ft_3d_ms / 1000.0
                csv_p.write_text("\n".join(rows) + "\n", encoding="utf-8")

            write_pm_phased(b_run / "presentmon.csv", 1000.0)
            write_pm_phased(h_run / "presentmon.csv", 800.0)

            pm_raw = presentmon.summarize_run(b_run)
            self.assertTrue(pm_raw["phases"]["detected"])
            self.assertEqual(pm_raw["phases"]["method"], "play_log")
            self.assertAlmostEqual(pm_raw["phases"]["split_s"], 4.0, places=2)
            self.assertGreater(pm_raw["fps_mean"], 5.0)  # blended menu inflates FPS

            pm_auto = presentmon.summarize_run(b_run, auto_3d=True)
            self.assertTrue(pm_auto["window"]["auto_3d_applied"])
            self.assertAlmostEqual(pm_auto["fps_mean"], 1.0, places=2)

            # 2. MangoHud CSV without play.log uses frametime_transition + column aliases (`vram`, `ram`, `gpu_usage`, `cpu_usage`)
            mh_base = root / "mh_base"
            mh_head = root / "mh_head"
            mh_base.mkdir()
            mh_head.mkdir()

            def write_mh_phased(dir_p: Path, ft_3d_ms: float, vram_gb: float, gpu_pct: float) -> None:
                lines = [
                    "os,cpu,gpu,ram,kernel,driver,cpuscheduler",
                    "Linux,Ryzen,RTX,32000000,6.12,565,scx",
                    "fps,frametime,cpu_usage,gpu_usage,vram,ram,gpu_temp,gpu_power,elapsed",
                ]
                t_ns = 0
                for _ in range(100):  # 5 seconds @ 50ms spacing (20ms ft) -> clean 5 x 1s pre-3D buckets
                    lines.append(f"50.0,20.0,20.0,30.0,2.0,10.0,50,80,{t_ns}")
                    t_ns += 50_000_000
                for _ in range(8):  # heavy 3D regime
                    lines.append(f"{1000.0 / ft_3d_ms:.2f},{ft_3d_ms:.2f},35.0,{gpu_pct:.1f},{vram_gb:.1f},14.0,68,260,{t_ns}")
                    t_ns += int(ft_3d_ms * 1_000_000)
                (dir_p / "mangohud.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_mh_phased(mh_base, 1219.5, 7.0, 95.0)
            write_mh_phased(mh_head, 1000.0, 6.0, 92.0)

            mh_blend = presentmon.compare_runs(mh_base, mh_head)
            codes = {w["code"] for w in mh_blend["warnings"]}
            self.assertIn("PHASE_BLEND_DETECTED", codes)
            self.assertEqual(mh_blend["base"]["phases"]["method"], "frametime_transition")
            self.assertGreater(mh_blend["base"]["phases"]["pre_3d"]["fps_mean"], 40.0)
            self.assertLess(mh_blend["base"]["phases"]["steady_3d"]["fps_mean"], 1.5)

            mh_clean = presentmon.compare_runs(mh_base, mh_head, auto_3d=True)
            self.assertFalse(any(w["code"] == "PHASE_BLEND_DETECTED" for w in mh_clean["warnings"]))
            self.assertTrue(mh_clean["window"]["auto_3d_applied"])
            self.assertAlmostEqual(mh_clean["base"]["fps_mean"], 0.82, places=2)
            self.assertAlmostEqual(mh_clean["head"]["fps_mean"], 1.0, places=2)
            self.assertAlmostEqual(mh_clean["mangohud"]["delta"]["vram_used_mb_med"], -1024.0, places=1)
            self.assertAlmostEqual(mh_clean["mangohud"]["delta"]["gpu_load_med_pct"], -3.0, places=1)

            md = presentmon.format_compare_markdown(mh_clean, base_label="mh_base", head_label="mh_head")
            self.assertIn("| MangoHud Telemetry | mh_base | mh_head | Delta |", md)
            self.assertIn("| VRAM Used med |", md)
            self.assertIn("_Window (auto_3d):", md)

            # 3. MCP tool count stays 12 and supports auto_3d
            self.assertEqual(len(mcp_server.TOOLS), 12)
            mcp_res = mcp_server.dispatch_tool("larp_qa_compare_runs", {
                "base_path": str(mh_base),
                "head_path": str(mh_head),
                "auto_3d": True,
            })
            self.assertTrue(mcp_res["ok"])
            self.assertTrue(mcp_res["compare"]["window"]["auto_3d_applied"])

            # 4. Dashboard GET /api/compare with from_s, to_s, auto_3d=1 + invalid bounds check
            (bdir / "larp-seal.json").write_text(json.dumps({"tag": "b1"}), encoding="utf-8")
            (hdir / "larp-seal.json").write_text(json.dumps({"tag": "h1"}), encoding="utf-8")
            srv = dash_server.make_server(builds_root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                url_auto = f"http://127.0.0.1:{port}/api/compare?base_build=b1&base_run=base_run&head_build=h1&head_run=head_run&auto_3d=1"
                with urllib.request.urlopen(url_auto, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                self.assertTrue(payload["compare"]["window"]["auto_3d_applied"])

                url_win = f"http://127.0.0.1:{port}/api/compare?base_build=b1&base_run=base_run&head_build=h1&head_run=head_run&from_s=0&to_s=3.5"
                with urllib.request.urlopen(url_win, timeout=5) as resp:
                    payload_win = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload_win["ok"])
                self.assertGreater(payload_win["compare"]["base"]["fps_mean"], 40.0)

                bad_url = f"http://127.0.0.1:{port}/api/compare?base_build=b1&base_run=base_run&head_build=h1&head_run=head_run&from_s=5&to_s=2"
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_url, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v040_pr_watch_prelude_stripping_and_copy_lint_http_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prelude = (
                "event-listen: connecting to local socket\n"
                "event-listen: warning line 2\n"
                "event-listen: warning line 3\n"
                "event-listen: warning line 4\n"
                "event-listen: warning line 5\n"
                "event-listen: ready\n"
            )

            def fake_gh_with_prelude(args: list[str]) -> str:
                if args[:2] == ["api", "user"]:
                    return prelude + "reviewer_self\n"
                if args[:2] == ["search", "prs"]:
                    return prelude + json.dumps([
                        {"number": 42, "title": "Fix depth sync", "state": "OPEN", "updatedAt": "2026-12-09T01:00:00Z", "url": "https://example.invalid/42"},
                    ])
                if args[:2] == ["search", "issues"]:
                    return prelude + "[]"
                if args[:2] == ["pr", "view"]:
                    return prelude + json.dumps({
                        "number": 42,
                        "title": "Fix depth sync",
                        "state": "OPEN",
                        "reviewDecision": "CHANGES_REQUESTED",
                        "mergeable": "MERGEABLE",
                        "updatedAt": "2026-12-09T01:00:00Z",
                        "url": "https://example.invalid/42",
                        "comments": [],
                        "reviews": [
                            {"author": {"login": "maintainer"}, "state": "CHANGES_REQUESTED", "submittedAt": "2026-12-09T01:00:00Z", "body": "Please add a regression test"},
                        ],
                    })
                return prelude + "[]"

            pw = pr_watch.check_pr_watch(
                repo="example/repo",
                state_path=root / "pw_state.json",
                run_gh_fn=fake_gh_with_prelude,
            )
            self.assertTrue(pw["ok"])
            self.assertEqual(pw["self_login"], "reviewer_self")
            self.assertEqual(pw["attention_count"], 1)
            self.assertEqual(pw["items"][0]["number"], 42)
            self.assertIn("CHANGES_REQUESTED", pw["items"][0]["reasons"])

            builds_root = root / "builds"
            builds_root.mkdir()
            srv = dash_server.make_server(builds_root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def post_lint(payload: dict, origin: str | None = None) -> tuple[int, dict]:
                    headers = {"Content-Type": "application/json"}
                    if origin is not None:
                        headers["Origin"] = origin
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/copy-lint",
                        data=json.dumps(payload).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as err:
                        return err.code, json.loads(err.read().decode("utf-8"))

                st_ok, res_ok = post_lint({"text": "Fixed the depth pass barrier order and verified p99."})
                self.assertEqual(st_ok, 200)
                self.assertTrue(res_ok["ok"])
                self.assertEqual(res_ok["issue_count"], 0)

                st_bad, res_bad = post_lint({
                    "text": "We leverage the new render color optimization cleanly.",
                    "profile": "au_dev",
                    "rules": {
                        "schema_version": 1,
                        "profiles": {"au_dev": {"max_chars": 500, "jargon_firewall": False, "require_au_english": True}},
                        "us_to_au_spellings": {"color": "colour", "optimization": "optimisation"},
                    },
                })
                self.assertEqual(st_bad, 200)
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["rules_source"], "inline")
                self.assertIn("ai_buzzword", res_bad["counts_by_category"])
                self.assertIn("au_spelling", res_bad["counts_by_category"])

                st_ext, _ = post_lint({"text": "hello", "rules_path": "rules.txt"})
                self.assertEqual(st_ext, 400)

                st_origin, _ = post_lint({"text": "hello"}, origin="https://evil.example.com")
                self.assertEqual(st_origin, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v041_agent_manifest_and_snapshot_collector_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            b1 = root / "b1"
            r1 = b1 / "runs" / "r1"
            r1.mkdir(parents=True)
            (b1 / "larp-seal.json").write_text(json.dumps({"tag": "b1"}), encoding="utf-8")
            (r1 / "play.log").write_text("2026-12-09T01:00:00Z INFO app: ok\n", encoding="utf-8")
            (r1 / "presentmon.csv").write_text(
                "CPUStartTimeInSeconds,FrameTime,CPUBusy,GPUBusy\n0.0,16.67,3.0,10.0\n0.02,16.67,3.0,10.0\n",
                encoding="utf-8",
            )

            srv = dash_server.make_server(root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/agent/manifest", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    mf = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(mf["schema_version"], 1)
                self.assertEqual(mf["name"], "larp-qa-command-center")
                self.assertEqual(mf["version"], "0.4.3")
                self.assertEqual(mf["start_with"], "/api/agent/snapshot")
                self.assertEqual(len(mf["tools"]), 12)
                self.assertEqual(mf["endpoints"]["copy_lint"], "POST /api/copy-lint")

                for snap_path in ("/api/agent/snapshot", "/api/snapshot"):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{snap_path}", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        sn = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(sn["ok"])
                    self.assertEqual(sn["status"], "ok")
                    self.assertIsInstance(sn["needs_attention"], int)
                    self.assertGreaterEqual(sn["summary"]["runs_count"], 1)
                    self.assertIn("broken_seals", sn["summary"])
                    self.assertIn("visual_inbox_open", sn["summary"])
                    self.assertIsInstance(sn["active_runs"], list)
                    self.assertIsInstance(sn["alerts"], list)

                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/agent/snapshot",
                    headers={"Host": f"evil.example:{port}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v042_pr_watch_single_pr_filter_and_manifest_visual_inbox_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv = dash_server.make_server(root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            orig_run_gh = pr_watch._run_gh
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/agent/manifest", timeout=5) as resp:
                    mf = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(mf["tools"]), 12)
                for key, expected in (
                    ("visual_inbox", "GET /api/visual-inbox"),
                    ("visual_inbox_create", "POST /api/visual-inbox"),
                    ("visual_inbox_annotate", "POST /api/visual-inbox/annotate"),
                    ("visual_inbox_image", "GET /api/visual-inbox/image"),
                ):
                    self.assertEqual(mf["endpoints"][key], expected)

                def fake_gh(args: list[str]) -> str:
                    if args[:2] == ["api", "user"]:
                        return "Jordanmuss99\n"
                    if args[:3] == ["pr", "view", "2910"]:
                        return json.dumps({
                            "number": 2910,
                            "title": "feat(gpu/sampler): LARP_ANISO_16",
                            "state": "OPEN",
                            "reviewDecision": "APPROVED",
                            "mergeable": "MERGEABLE",
                            "updatedAt": "2026-12-08T14:24:17Z",
                            "url": "https://example.invalid/2910",
                            "comments": [],
                            "reviews": [],
                        })
                    raise AssertionError(f"unexpected gh args for single-PR refresh: {args!r}")

                pr_watch._run_gh = fake_gh  # type: ignore[assignment]

                def post_refresh(payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/pr-watch/refresh",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as err:
                        return err.code, json.loads(err.read().decode("utf-8"))

                st, res = post_refresh({"repo": "example/repo", "pr": 2910})
                self.assertEqual(st, 200)
                self.assertTrue(res["ok"])
                self.assertEqual(res["total"], 1)
                self.assertEqual(res["items"][0]["number"], 2910)

                for bad_pr in (0, -3, True, "abc"):
                    bst, bres = post_refresh({"repo": "example/repo", "pr": bad_pr})
                    self.assertEqual(bst, 400)
                    self.assertFalse(bres["ok"])

                mcp_single = mcp_server.dispatch_tool("larp_qa_pr_watch", {"repo": "example/repo", "pr": 2910})
                self.assertEqual(mcp_single["total"], 1)
                self.assertEqual(mcp_single["items"][0]["number"], 2910)
            finally:
                pr_watch._run_gh = orig_run_gh  # type: ignore[assignment]
                srv.shutdown()
                srv.server_close()

    def test_v039_input_script_cli_seal_file_and_proton_ab_bench_dry_run(self) -> None:
        import os
        import shutil
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. `larp-qa input-script` CLI exposes generate_anti_orbit_script cleanly
            script_out = root / "scripts" / "unattended.txt"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    "input-script",
                    "--out", str(script_out),
                    "--press-a-times", "20,30,40",
                    "--keepalive-start-s", "50",
                    "--keepalive-end-s", "62",
                    "--interval-s", "6",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["press_a_times"], [20.0, 30.0, 40.0])
            text = script_out.read_text(encoding="utf-8")
            self.assertNotIn("\r", text)
            self.assertIn("20.00s press A 250", text)
            self.assertIn("40.00s press A 250", text)
            self.assertIn("50.00s stick r 0.02 0.0", text)
            self.assertIn("50.04s stick r -0.02 0.0", text)
            self.assertIn("62.08s stick r 0 0", text)

            # 2. `ab-compare` populates base_seal/head_seal for both seal dirs AND direct larp-seal.json file paths
            b_run = root / "run_base"
            h_run = root / "run_head"
            b_run.mkdir()
            h_run.mkdir()
            for rdir, ft in ((b_run, 20.0), (h_run, 18.0)):
                lines = ["TimeInSeconds,MsBetweenPresents,MsCPUBusy,MsGPUBusy"]
                for i in range(40):
                    lines.append(f"{i * (ft / 1000.0):.3f},{ft:.3f},6.0,14.0")
                (rdir / "presentmon.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

            b_seal_dir = root / "seal_base"
            (b_seal_dir / "bin").mkdir(parents=True)
            b_exe = b_seal_dir / "bin" / "larp.exe"
            b_exe.write_bytes(b"MZbase")
            b_sha = hashlib.sha256(b"MZbase").hexdigest()
            (b_seal_dir / "larp-seal.json").write_text(
                json.dumps({"tag": "base-tag", "commit_sha": "1111aaaa", "executable": str(b_exe), "executable_sha256": b_sha}),
                encoding="utf-8",
            )

            h_seal_dir = root / "seal_head"
            h_seal_dir.mkdir()
            h_sha = hashlib.sha256(b"MZhead").hexdigest()
            h_seal_file = h_seal_dir / "larp-seal.json"
            # Cross-host seal where recorded executable path does not exist locally -> metadata & sha fallback still populate
            h_seal_file.write_text(
                json.dumps({"tag": "head-tag", "commit_sha": "2222bbbb", "executable": "/nonexistent/bin/larp.exe", "executable_sha256": h_sha}),
                encoding="utf-8",
            )

            self.assertTrue(seal.check_seal(b_seal_dir / "larp-seal.json")["ok"])
            ab_res = bisect.run_ab_compare(b_run, h_run, base_seal=b_seal_dir, head_seal=h_seal_file)
            self.assertEqual(ab_res["base_seal"]["tag"], "base-tag")
            self.assertEqual(ab_res["base_seal"]["commit_sha"], "1111aaaa")
            self.assertEqual(ab_res["base_seal"]["executable_sha256"], b_sha)
            self.assertEqual(ab_res["head_seal"]["tag"], "head-tag")
            self.assertEqual(ab_res["head_seal"]["commit_sha"], "2222bbbb")
            self.assertEqual(ab_res["head_seal"]["executable_sha256"], h_sha)
            self.assertEqual(ab_res["provenance"]["base_commit"], "1111aaaa")
            self.assertEqual(ab_res["provenance"]["head_commit"], "2222bbbb")

            # 3. Generic scripts/proton-ab-bench.sh syntax, pure LF, and --dry-run
            proton_sh = REPO_ROOT / "scripts" / "proton-ab-bench.sh"
            self.assertTrue(proton_sh.is_file())
            self.assertNotIn(b"\r", proton_sh.read_bytes())
            if os.name == "posix" and shutil.which("bash"):
                subprocess.run(["bash", "-n", str(proton_sh)], check=True)
                fake_launch = root / "fake-launch.sh"
                fake_launch.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
                fake_launch.chmod(0o755)
                (h_seal_dir / "larp.exe").write_bytes(b"MZhead")
                dry = subprocess.run(
                    [
                        "bash", str(proton_sh),
                        "--launch-script", str(fake_launch),
                        "--base-bin", str(b_seal_dir / "bin"),
                        "--head-bin", str(h_seal_dir),
                        "--base-cache-dir", str(root / "cache-base"),
                        "--head-cache-dir", str(root / "cache-head"),
                        "--base-data-dir", str(root / "data-base"),
                        "--head-data-dir", str(root / "data-head"),
                        "--wineprefix", str(root / "pfx"),
                        "--input-script", "auto",
                        "--press-a-times", "25,35,45",
                        "--wait-3d-draws", "1000",
                        "--wait-3d-timeout", "240",
                        "--auto-3d",
                        "--cooldown", "15",
                        "--no-gamemode",
                        "--runs-dir", str(root / "qa-runs"),
                        "--mangohud-dir", str(root / "mh"),
                        "--tag", "dry-check",
                        "--dry-run",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("Proton A-B-A Benchmark Plan", dry.stdout)
                self.assertIn("--auto-3d", dry.stdout)
                self.assertIn("--no-gamemode", dry.stdout)
                self.assertIn("LARP_INPUT_SCRIPT=Z:", dry.stdout)
                self.assertIn(f"--head-seal \"{h_seal_file}\"", dry.stdout)

    def test_v044_minixs_play_log_periodic_mem_and_triage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "minixs_run"
            run_dir.mkdir()
            log_file = run_dir / "minixs-play-20261214-120000.log"
            log_file.write_text(
                "\n".join([
                    "# version=MiniXS v2.2.0-rc.6 (5cdc5e8) console=series-x build=release switches: res=1080p",
                    "2026-12-14T12:00:00Z INFO larp_gpu::host: 59.9 fps, 16.7 ms/frame (0.2 ms preparing: copies 0.0 ms 0.0 MB; 0.0 ms on the GPU; 0.0 ms copying back 0.0 MB), 1 draws/frame; dropped per frame: 0 without a host pipeline (10 being made), 0 indirect executions; RAM 4200 MB (4.10 GiB), commit 7400 MB (7.23 GiB)",
                    "2026-12-14T12:00:00Z INFO larp_gpu::host: video memory as the system counts it, periodic: the card's own: budget 7181 MB, in use 1400 MB, 3718 MB could still be reserved, 0 MB reserved; the PC's shared with the card: budget 15494 MB, in use 320 MB, 7875 MB could still be reserved, 0 MB reserved",
                    "2026-12-14T12:00:10Z INFO larp_gpu::pipeline::make: pipelines: every queued one is made, the title gets its input made=500 loaded_with_blob=400 skipped_with_blob=90 created_without_blob=10 shader_cache_hits=95 shader_cache_misses=5 pipeline_queue_peak=250",
                    "2026-12-14T12:01:00Z INFO larp_gpu::host: 30.0 fps, 33.3 ms/frame (5.5 ms preparing: copies 0.1 ms 0.2 MB; 0.5 ms on the GPU; 0.0 ms copying back 0.0 MB), 5500 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions; RAM 8800 MB (8.59 GiB), commit 17500 MB (17.09 GiB)",
                    "2026-12-14T12:01:00Z INFO larp_gpu::host: video memory as the system counts it, periodic: the card's own: budget 6752 MB, in use 5400 MB, 3718 MB could still be reserved, 0 MB reserved; the PC's shared with the card: budget 15494 MB, in use 880 MB, 7875 MB could still be reserved, 0 MB reserved",
                ]) + "\n",
                encoding="utf-8",
            )

            self.assertEqual(log_metrics.find_play_log(run_dir), log_file)
            parsed = log_metrics.parse_play_log(run_dir)
            self.assertTrue(parsed["present"])
            self.assertEqual(parsed["version_info"]["runtime"], "MiniXS")
            self.assertEqual(parsed["version_info"]["version"], "v2.2.0-rc.6")
            self.assertEqual(parsed["version_info"]["commit"], "5cdc5e8")
            self.assertEqual(parsed["samples"]["memory_samples"], 2)
            self.assertEqual(parsed["memory"]["card_budget_mb"], 6752)
            self.assertEqual(parsed["memory"]["card_3d_med_mb"], 5400.0)
            self.assertEqual(parsed["memory"]["shared_3d_med_mb"], 880.0)
            self.assertEqual(parsed["memory"]["process_med_mb"], 8800.0)
            self.assertEqual(parsed["pipelines"]["made"], 500)

            tri_dir = triage.triage_run(run_dir)
            self.assertTrue(tri_dir["ok"])
            self.assertEqual(tri_dir["play_log"]["version_info"]["runtime"], "MiniXS")
            tri_file = triage.triage_run(log_file)
            self.assertTrue(tri_file["ok"])
            self.assertEqual(tri_file["play_log"]["memory"]["card_3d_med_mb"], 5400.0)

            sess_dir = root / "session_run"
            sess_dir.mkdir()
            (sess_dir / "session.log").write_text(log_file.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(log_metrics.find_play_log(sess_dir), sess_dir / "session.log")

            seal_dir = root / "minixs_seal"
            seal_dir.mkdir()
            fake_exe = seal_dir / "MiniXS.exe"
            fake_exe.write_bytes(b"MZminixs")
            (seal_dir / "larp-seal.json").write_text(
                json.dumps({
                    "tag": "minixs-v2.2.0",
                    "commit_sha": "5cdc5e8",
                    "executable": str(fake_exe),
                    "executable_sha256": seal.sha256_file(fake_exe),
                }),
                encoding="utf-8",
            )
            self.assertTrue(seal.check_seal(seal_dir)["ok"])


if __name__ == "__main__":
    unittest.main()
