"""Clean-room unit tests for M57 A-B-A control bracketing & bimodal regime guard."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from larp_qa import bisect, cli, mcp_server  # noqa: E402


def _write_synthetic_run(
    run_dir: Path,
    *,
    ft_ms: float,
    cpu_ms: float,
    gpu_ms: float,
    prep_ms: float,
    gpu_wait_ms: float,
    card_mb: int,
    inflight: int,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    fps = round(1000.0 / ft_ms, 2)
    pm_lines = ["CPUStartTime,FrameTime,CPUBusy,GPUBusy"]
    for i in range(25):
        pm_lines.append(f"{i * ft_ms:.3f},{ft_ms:.3f},{cpu_ms:.3f},{gpu_ms:.3f}")
    (run_dir / "presentmon.csv").write_text("\n".join(pm_lines) + "\n", encoding="utf-8")
    (run_dir / "play.log").write_text(
        "\n".join([
            f"2026-12-08T10:00:00Z INFO gpu::host: {fps} fps, {ft_ms:.1f} ms/frame ({prep_ms:.1f} ms preparing: copies 0.5 ms 2.0 MB; {gpu_wait_ms:.2f} ms on the GPU; 0.1 ms copying back 0.0 MB), 4000 draws/frame; dropped per frame: 0 without a host pipeline (0 being made), 0 indirect executions; busy",
            f"2026-12-08T10:00:01Z INFO gpu::host:   card memory, the system's count: the card's own in use {card_mb} MB of a budget of 11228 MB, the PC's shared with the card in use 600 MB of 32000 MB",
            f"2026-12-08T10:00:01Z INFO gpu::shadow: memory: process 9000 MB private and resident; host copies of title memory 10 alive 120 MB; placed textures kept 40; snapshot buffers kept 4 MB; submissions started and not finished {inflight}; objects waiting for one to finish 120",
        ]) + "\n",
        encoding="utf-8",
    )
    return run_dir


class TestAbaBracketAndBimodalGuard(unittest.TestCase):
    def test_bimodal_control_confounded_vs_unconditional_regression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Identical baseline binary landing in two queue attractors: A1 fast (inflight=11) vs A2 slow (inflight=6).
            a1 = _write_synthetic_run(
                root / "ctrl_a1",
                ft_ms=41.2, cpu_ms=40.5, gpu_ms=36.5, prep_ms=8.3, gpu_wait_ms=4.0, card_mb=7956, inflight=11,
            )
            a2 = _write_synthetic_run(
                root / "ctrl_a2",
                ft_ms=49.7, cpu_ms=49.0, gpu_ms=37.0, prep_ms=7.8, gpu_wait_ms=10.5, card_mb=7956, inflight=6,
            )
            # Candidate matching A2 attractor with zero prep/VRAM regression -> confounded only against A1 => INCONCLUSIVE.
            b_confounded = _write_synthetic_run(
                root / "cand_clean_slow_mode",
                ft_ms=50.0, cpu_ms=49.2, gpu_ms=37.1, prep_ms=8.0, gpu_wait_ms=10.8, card_mb=7956, inflight=6,
            )
            res_inc = bisect.run_ab_compare(a1, b_confounded, base2_ref=a2)
            self.assertEqual(res_inc["verdict"]["verdict"], "INCONCLUSIVE")
            self.assertTrue(res_inc["verdict"]["hold"])
            self.assertTrue(res_inc["aba"]["bimodal_control"])
            warn_codes = {w["code"] for w in res_inc["verdict"]["warnings"]}
            self.assertIn("BIMODAL_CONTROL_REGIME", warn_codes)
            self.assertIn("ABA_CONFOUNDED_REGIME_METRIC", warn_codes)

            # Candidate also has +1.1 ms prep & +70.5 MB card_3d zero-overlap regression => unconditional HOLD.
            b_real = _write_synthetic_run(
                root / "cand_real_reg",
                ft_ms=51.4, cpu_ms=50.8, gpu_ms=37.6, prep_ms=9.4, gpu_wait_ms=10.8, card_mb=8026, inflight=6,
            )
            res_hold = bisect.run_ab_compare(a1, b_real, base2_ref=a2, out_dir=root / "ab_out")
            self.assertEqual(res_hold["verdict"]["verdict"], "HOLD")
            self.assertTrue(any("prep_3d_med_delta" in r for r in res_hold["aba"]["unconditional_reasons"]))
            self.assertTrue(res_hold["aba"]["bimodal_free_signals"]["prep_3d_med_ms"]["zero_overlap_higher"])
            self.assertTrue(res_hold["aba"]["bimodal_free_signals"]["card_3d_med_mb"]["zero_overlap_higher"])
            self.assertIn("A-B-A Control Bracket", res_hold["markdown"])
            self.assertTrue((root / "ab_out" / "ab_verdict.json").is_file())

    def test_aba_interleave_runner_cli_mcp_and_single_run_suspect_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            order: list[str] = []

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
                order.append(f"{label}:{commit}")
                return _write_synthetic_run(
                    out_dir,
                    ft_ms=41.0, cpu_ms=40.0, gpu_ms=36.0, prep_ms=8.0, gpu_wait_ms=4.0, card_mb=7900, inflight=10,
                )

            res = bisect.run_ab_compare(
                "c_base",
                "c_head",
                aba_interleave=True,
                out_dir=root / "inter",
                runner_fn=fake_runner,
            )
            self.assertEqual(order, ["base:c_base", "head:c_head", "base2:c_base"])
            self.assertEqual(res["verdict"]["verdict"], "KEEP")
            self.assertFalse(res["aba"]["bimodal_control"])

            # Single-control compare with sharp inflight + gpu_wait shift emits MODAL_REGIME_SHIFT_SUSPECT.
            a1 = _write_synthetic_run(
                root / "single_a1",
                ft_ms=41.0, cpu_ms=40.0, gpu_ms=36.0, prep_ms=8.0, gpu_wait_ms=4.0, card_mb=7900, inflight=11,
            )
            b_slow = _write_synthetic_run(
                root / "single_b",
                ft_ms=41.5, cpu_ms=40.5, gpu_ms=36.2, prep_ms=8.1, gpu_wait_ms=10.5, card_mb=7900, inflight=6,
            )
            single = bisect.run_ab_compare(a1, b_slow)
            self.assertEqual(single["verdict"]["verdict"], "KEEP")
            self.assertIn("MODAL_REGIME_SHIFT_SUSPECT", {w["code"] for w in single["verdict"]["warnings"]})

            # CLI --base2 and MCP larp_qa_bisect forwarding base2_ref
            rc = cli.main(["ab-compare", "--base", str(a1), "--head", str(b_slow), "--base2", str(a1)])
            self.assertEqual(rc, 0)
            mcp_resp = mcp_server.handle_rpc_request({
                "jsonrpc": "2.0",
                "id": 77,
                "method": "tools/call",
                "params": {
                    "name": "larp_qa_bisect",
                    "arguments": {"baseline_run": str(a1), "head_ref": str(b_slow), "base2_ref": str(a1)},
                },
            })
            self.assertFalse(mcp_resp["result"]["isError"])
            mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
            self.assertIsNotNone(mcp_data["aba"])
            self.assertEqual(mcp_data["verdict"]["verdict"], "KEEP")

    def test_wave15_prep_shifted_off_title_threads_vs_strict_shared_hold(self) -> None:
        base_comp = {
            "ok": True,
            "base": {"fps_mean": 22.0, "ft_p50_ms": 45.4, "cpu_busy_med_ms": 44.0, "gpu_busy_med_ms": 36.5},
            "head": {"fps_mean": 28.5, "ft_p50_ms": 35.1, "cpu_busy_med_ms": 34.0, "gpu_busy_med_ms": 36.7},
            "delta": {"ft_p50_ms": -10.3, "cpu_busy_med_ms": -10.0, "gpu_busy_med_ms": 0.2},
            "scenes": {},
            "play_log": {
                "base": {"frame_3d": {"prep_3d_med_ms": 7.5}, "pipelines": {"shader_cache_misses": 0}},
                "head": {"frame_3d": {"prep_3d_med_ms": 12.5}, "pipelines": {"shader_cache_misses": 0}},
                "delta": {"prep_3d_med_ms": 5.0, "shared_3d_med_mb": 12.0, "shared_max_mb": 20.0},
                "decomposition": {"delta_non_prep_cpu_ms": -15.0},
            },
            "warnings": [],
        }

        # 1. prep_3d up +5.0ms with larger net CPUBusy drop (-10.0ms) & higher FPS / lower ft_p50 (shared <= 64MB) -> KEEP + advisory
        v_shift = bisect.evaluate_ab_verdict(base_comp)
        self.assertEqual(v_shift["verdict"], "KEEP")
        self.assertFalse(v_shift["hold"])
        self.assertIn("PREP_SHIFTED_OFF_TITLE_THREADS", {w["code"] for w in v_shift["warnings"]})

        # 2. prep_3d up +5.0ms without strictly larger net CPUBusy drop (flat or -3.0ms) -> strict HOLD
        flat_cpu = json.loads(json.dumps(base_comp))
        flat_cpu["head"]["cpu_busy_med_ms"] = 41.0
        flat_cpu["delta"]["cpu_busy_med_ms"] = -3.0
        v_flat = bisect.evaluate_ab_verdict(flat_cpu)
        self.assertEqual(v_flat["verdict"], "HOLD")
        self.assertTrue(v_flat["hold"])
        self.assertTrue(any(r.startswith("prep_3d_med_delta=") for r in v_flat["reasons"]))

        # 3. Even with PREP_SHIFTED_OFF_TITLE_THREADS, shared_3d_med_delta > +64.0 MB stays strict HOLD
        shared_creep = json.loads(json.dumps(base_comp))
        shared_creep["play_log"]["delta"]["shared_3d_med_mb"] = 189.0
        v_shared = bisect.evaluate_ab_verdict(shared_creep)
        self.assertEqual(v_shared["verdict"], "HOLD")
        self.assertTrue(v_shared["hold"])
        self.assertTrue(any(r.startswith("shared_3d_med_delta=") for r in v_shared["reasons"]))
        self.assertIn("PREP_SHIFTED_OFF_TITLE_THREADS", {w["code"] for w in v_shared["warnings"]})

    def test_wave17_non_prep_arithmetic_shift_advisory_vs_strict_holds(self) -> None:
        base_comp = {
            "ok": True,
            "base": {"fps_mean": 40.0, "ft_p50_ms": 25.0, "cpu_busy_med_ms": 18.0, "gpu_busy_med_ms": 24.0},
            "head": {"fps_mean": 40.2, "ft_p50_ms": 24.8, "cpu_busy_med_ms": 17.8, "gpu_busy_med_ms": 24.1},
            "delta": {"ft_p50_ms": -0.2, "cpu_busy_med_ms": -0.2, "gpu_busy_med_ms": 0.1},
            "scenes": {},
            "play_log": {
                "base": {"frame_3d": {"prep_3d_med_ms": 6.5}, "pipelines": {"shader_cache_misses": 0}},
                "head": {"frame_3d": {"prep_3d_med_ms": 3.8}, "pipelines": {"shader_cache_misses": 0}},
                "delta": {"prep_3d_med_ms": -2.7, "shared_3d_med_mb": 8.0, "shared_max_mb": 16.0},
                "decomposition": {"delta_non_prep_cpu_ms": 2.5},
            },
            "warnings": [],
        }

        # 1. Arithmetic shift from faster prep_3d (-2.70ms) with flat/faster CPUBusy/GPUBusy/FPS -> KEEP + advisory
        v_shift = bisect.evaluate_ab_verdict(base_comp)
        self.assertEqual(v_shift["verdict"], "KEEP")
        self.assertFalse(v_shift["hold"])
        self.assertIn("NON_PREP_ARITHMETIC_SHIFT", {w["code"] for w in v_shift["warnings"]})

        # 2. Genuine non-prep CPU slowdown with only tiny prep drop (-0.40ms) -> strict HOLD
        tiny_prep = json.loads(json.dumps(base_comp))
        tiny_prep["delta"]["cpu_busy_med_ms"] = 1.2
        tiny_prep["head"]["cpu_busy_med_ms"] = 19.2
        tiny_prep["play_log"]["delta"]["prep_3d_med_ms"] = -0.4
        tiny_prep["play_log"]["decomposition"]["delta_non_prep_cpu_ms"] = 1.6
        v_tiny = bisect.evaluate_ab_verdict(tiny_prep)
        self.assertEqual(v_tiny["verdict"], "HOLD")
        self.assertTrue(v_tiny["hold"])
        self.assertTrue(any(r.startswith("non_prep_cpu_delta=") for r in v_tiny["reasons"]))

        # 3. Genuine CPUBusy regression (+1.80ms) even with -2.70ms prep drop -> strict HOLD
        cpu_reg = json.loads(json.dumps(base_comp))
        cpu_reg["head"]["cpu_busy_med_ms"] = 19.8
        cpu_reg["delta"]["cpu_busy_med_ms"] = 1.8
        cpu_reg["play_log"]["decomposition"]["delta_non_prep_cpu_ms"] = 4.5
        v_cpu = bisect.evaluate_ab_verdict(cpu_reg)
        self.assertEqual(v_cpu["verdict"], "HOLD")
        self.assertTrue(any(r.startswith("cpu_busy_delta=") for r in v_cpu["reasons"]))
        self.assertTrue(any(r.startswith("non_prep_cpu_delta=") for r in v_cpu["reasons"]))

        # 4. GPU or FPS regression alongside -2.70ms prep drop -> strict HOLD without NON_PREP_ARITHMETIC_SHIFT
        gpu_reg = json.loads(json.dumps(base_comp))
        gpu_reg["head"]["gpu_busy_med_ms"] = 26.0
        gpu_reg["delta"]["gpu_busy_med_ms"] = 2.0
        v_gpu = bisect.evaluate_ab_verdict(gpu_reg)
        self.assertEqual(v_gpu["verdict"], "HOLD")
        self.assertTrue(any(r.startswith("gpu_busy_delta=") for r in v_gpu["reasons"]))
        self.assertNotIn("NON_PREP_ARITHMETIC_SHIFT", {w["code"] for w in v_gpu["warnings"]})

        fps_reg = json.loads(json.dumps(base_comp))
        fps_reg["head"]["fps_mean"] = 36.0
        v_fps = bisect.evaluate_ab_verdict(fps_reg)
        self.assertEqual(v_fps["verdict"], "HOLD")
        self.assertTrue(any(r.startswith("fps_drop_pct=") for r in v_fps["reasons"]))
        self.assertNotIn("NON_PREP_ARITHMETIC_SHIFT", {w["code"] for w in v_fps["warnings"]})

        # 5. shared_3d_med_delta > +64.0 MB remains strict HOLD even when arithmetic shift advisory fires
        shared_reg = json.loads(json.dumps(base_comp))
        shared_reg["play_log"]["delta"]["shared_3d_med_mb"] = 70.0
        v_shared = bisect.evaluate_ab_verdict(shared_reg)
        self.assertEqual(v_shared["verdict"], "HOLD")
        self.assertTrue(v_shared["hold"])
        self.assertTrue(any(r.startswith("shared_3d_med_delta=") for r in v_shared["reasons"]))
        self.assertIn("NON_PREP_ARITHMETIC_SHIFT", {w["code"] for w in v_shared["warnings"]})


if __name__ == "__main__":
    unittest.main()
