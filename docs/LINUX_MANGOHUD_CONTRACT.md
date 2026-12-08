# Linux MangoHud CSV & `v0.3.6` Cross-Platform Contract

This document defines the clean-room telemetry ingestion, dashboard, POSIX launcher, and MCP schema contract for Linux (`feat/linux-mangohud-support`, targeting `v0.3.5`).

## 1. File Discovery

Run directories and batch inputs must accept PresentMon and MangoHud CSVs interchangeably:

- **Single run discovery (`find_frame_csv` / fallback from `find_presentmon_csv`):**
  1. `presentmon.csv`
  2. `mangohud.csv`
  3. `*presentmon*.csv`
  4. `*mangohud*.csv`
  5. Header-sniffed `*.csv` whose first 5 lines include a MangoHud `frametime` column (`frametime`).
- **4-scene batch discovery (`discover_scene_csvs`):**
  - Check `batch_4scene_summary.json` entries accepting `presentmon_csv`, `mangohud_csv`, or `frame_csv`.
  - Fall back to `*_presentmon.csv` and `*_mangohud.csv` in deterministic sorted order.

## 2. Parsing & Unit Normalization

- **Preamble skipping:** MangoHud logs may start with a 2-line system-info metadata block (`os,cpu,gpu,ram,kernel,driver,...`). Parse that metadata into an optional `system_info` dict and locate the actual frame-table CSV header dynamically rather than assuming line 1.
- **Frame time (`ft`, ms):** Read `frametime` in milliseconds (`ms`). Fall back to `1000.0 / fps` only when `frametime` is absent and `fps > 0`.
- **Timestamps (`s`, seconds):** Convert live MangoHud `elapsed` from nanoseconds (`ns`, `/ 1e9`) — while auto-detecting microseconds (`us`, `/ 1e6`), milliseconds (`ms`, `/ 1e3`), and seconds (`s`, `1.0`) — relative to sample 0. Fall back to cumulative `frametime / 1000.0` if `elapsed` is absent or non-monotonic.
- **CPU / GPU busy semantics:** Do **not** fabricate `CPUBusy` or `GPUBusy` (`cpu_busy_med_ms` / `gpu_busy_med_ms`) from percentage utilization (`cpu_load` / `gpu_load`). Leave `cpu` and `gpu` as `None` when not measured in milliseconds so `evaluate_ab_verdict` and `non_prep_cpu_ms` remain uncorrupted.

## 3. Backward-Compatible Summary & Comparison Output

Preserve all existing top-level keys returned by `summarize_rows`, `summarize_run`, and `compare_runs`:

- Add `"telemetry_source": "presentmon" | "mangohud"`.
- Add an optional `"mangohud"` block (when source is `mangohud`) containing:
  - `gpu_load_med_pct`
  - `cpu_load_med_pct`
  - `vram_used_mb_med`, `vram_used_mb_max`
  - `ram_used_mb_med`, `ram_used_mb_max`
  - `gpu_temp_med_c`, `gpu_power_med_w`
  - `system_info` (normalized OS/CPU/GPU/kernel/driver metadata)
- Normalize memory columns cleanly across GiB / MiB / raw byte scales into MB.

## 4. Dashboard, Launcher & Clean-Room Security

- Update `_dir_sig` in `src/larp_qa/dashboard/server.py` to hash `mangohud.csv` and `*_mangohud.csv` alongside existing files.
- Provide `start-dashboard.sh` mirroring `start-dashboard.ps1` (`LARP_QA_BUILDS_DIR`, `LARP_QA_RUNS_DIR`, `LARP_QA_FIXTURES_DIR`, `LARP_QA_COPILOT_DIR`, loopback host `127.0.0.1`, configurable port).
- Preserve strict localhost-only binding, `Host` loopback checks, same-origin `POST` checks, and `Path.is_relative_to` traversal containment.

## 5. MCP Tool Budget Invariant

- `src/larp_qa/mcp_server.py` currently exposes `12` tools (contract cap: `8-12` tools).
- Keep the tool count within `8-12`. Make `larp_qa_compare_runs`, `larp_qa_triage_run`, and `larp_qa_bisect` transparently ingest MangoHud runs via `presentmon.py` rather than adding separate MangoHud-specific MCP tools.

## 6. PR Merge Verification Gates

Before merging `feat/linux-mangohud-support`:

1. Synthetic clean-room unit tests covering preamble skipping, `elapsed` `ns`/`us` -> `s`, `frametime` stats, `mangohud` VRAM/RAM/load summary, 4-scene batch compare, and `GET /api/compare` Markdown output.
2. `PYTHONPATH=src python -B -m pytest -v tests` passes (`0` failures).
3. `node --check src/larp_qa/dashboard/static/app.js` exits `0`.
4. `PYTHONPATH=src python -B -m larp_qa.cli scrub-check . --json` reports `ok: true, violation_count: 0` (zero real `/home/<username>/` paths, zero binaries, zero real game screenshots).
