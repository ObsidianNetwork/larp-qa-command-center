# larp-qa-command-center (`v0.4.3`)

Title-agnostic QA CLI, PresentMon 2.x & Linux MangoHud CSV before/after comparator (with auto steady-3D phase-split windowing), `play.log` CPU/memory telemetry parser (`prep` vs `non_prep_cpu_ms`, `PREP_SHIFTED_OFF_TITLE_THREADS` & symmetric `NON_PREP_ARITHMETIC_SHIFT` advisories, and shared/VRAM creep), isolated `ab-compare` (with optional `A-B-A` bimodal control bracket) / `bisect` runner with `KEEP`/`HOLD`/`INCONCLUSIVE` verdicts, cross-platform zero-D3D12-hook `visual-sidecar`, 4x nearest-neighbor zoomed visual diff & outside-git PR evidence packager, upstream GitHub `pr-watch` (prelude-resilient `gh` JSON parsing), clean-room `copy-lint` (`CLI`, `MCP`, and loopback `POST /api/copy-lint`), unified agent collector endpoints (`GET /api/agent/manifest`, `GET /api/agent/snapshot`), 12-tool pure-stdlib MCP server, and a 5-tab Obsidian Mission Control localhost dashboard designed for `larpcity/larp` PR verification.

## 1-Click Localhost Dashboard

```powershell
# Uses portable relative defaults (.\qa-data\{builds,fixtures,copilot}), or override via env/flags:
.\start-dashboard.ps1
# Or with explicit directories / LARP_QA_* environment variables:
.\start-dashboard.ps1 -BuildsDir <builds-dir> -RunsDir <runs-dir> -FixturesDir <fixtures-dir> -CopilotDir <copilot-dir> -Port 8765
# Env overrides: LARP_QA_BUILDS_DIR, LARP_QA_RUNS_DIR, LARP_QA_FIXTURES_DIR, LARP_QA_COPILOT_DIR
# Opens on http://127.0.0.1:8765 (strict loopback-only; Host + same-origin POST + path-containment guards)
```

### 5 Dashboard Tabs (`v0.4.3`)
1. **Builds & PR Watch** — Sealed `larp-seal.json` verifier (`SHA-256`, `mimalloc` policy, `shader-replace` count) plus cached/live upstream GitHub PR & issue review watcher (`larpcity/larp`) and worker/adapter topology panel.
2. **Before / After Bench** — Interactive `GET /api/compare` (`from_s`, `to_s`, and `Auto Steady-3D` phase-split windowing) baseline-vs-head PresentMon/MangoHud + `play.log` comparator (`p50`/`p90`/`p99`/`p999`/`ft_max`, `prep_3d_med_ms`, `non_prep_cpu_ms`, `gpu_wait_3d_med_ms`, MangoHud GPU/VRAM/load telemetry, `PHASE_BLEND_DETECTED` alerts, steady/peak/creep `shared` & `card` MB, `KEEP`/`HOLD` verdict chips, SVG bar delta chart, and copy-paste Markdown PR table).
3. **Visual Gate & Diff** — Numeric-sorted, boot-black-filtered Artifact `(A)`/`(B)`/`(C)` scores, thumbnail gallery with `10x` stretch toggle, **PR-style A/B visual diff slider** (`Split Slider`, `Side-by-Side`, `Difference`, and `4x |delta|` heatmap + SSIM/PSNR via `/api/visual-diff` & `/api/visual-diff/raw-image`), and **Visual Annotation & Bug Inbox** (live sidecar + silent A-B-A captures, box/arrow/freehand canvas annotator, tags, `play.log`/build SHA/frame provenance via `/api/visual-inbox`).
4. **Live Co-Pilot** — Non-intrusive live capture (`--stretch 1|5|10`, `--beep`), `BenchCtrlV2` pose/readiness flags (`offsets_verified`, `camera_settled`, `streaming_idle`), Waypoint JSON bookmarks (`/api/copilot/waypoints` & `/api/copilot/warp`), allowlisted `live_ctrl.ini` writer, `<100 ms` `passes_now` trigger, and SHA-256 verified fixture manager.
5. **Pass Inspector** — Side-by-side raw vs intermediate buffer viewer (`PRB1`/`.raw`/`.png`: `raw`, `tonemap`, `heatmap`, `depth`, `mv`, `r11g11b10` `DXGI_FORMAT_R11G11B10_FLOAT` HDR) with a `1x`–`10x` stretch slider and shader-hash pass metadata table.

Includes a 6-card telemetry KPI bar, a top Needs-Attention banner for actionable PR reviews/replies, and a `Ctrl+K` quick-jump filter palette.

## Dashboard & Tooling Screenshots

*Rendered strictly from synthetic clean-room test patterns, synthetic metrics, and synthetic `PRB1` buffers (zero real title frames):*

![Before / After Bench Comparison](docs/screenshots/compare-ab.png)
![Visual Diff 4x Nearest-Neighbor Crop & SSIM Heatmap](docs/screenshots/visual-diff-4x.png)
![Pass Inspector — HDR R11G11B10 Tonemap](docs/screenshots/pass-inspector-hdr.png)
![Pass Inspector — Motion Vectors](docs/screenshots/pass-inspector-mv.png)

## CLI Quickstart

```powershell
# PresentMon 2.x / MangoHud + play.log before/after comparison (Markdown PR table; auto-trim pre-3D warmup)
python -B -m larp_qa.cli compare --base <base-run-dir> --head <head-run-dir> --auto-3d --markdown
python -B -m larp_qa.cli compare --base <base-run-dir> --head <head-run-dir> --from-s 60 --to-s 180 --markdown

# Paired A/B runner with KEEP/HOLD regression gate (frame-time, non_prep_cpu, memory creep)
python -B -m larp_qa.cli ab-compare --base <base-run-dir> --head <head-run-dir> --json

# Binary-search commit bisection over pre-captured runs or pluggable --runner command
python -B -m larp_qa.cli bisect --baseline <base-run-dir> --commits c1,c2,c3,c4 --runs-map runs.json --json

# 4x nearest-neighbor zoomed side-by-side diff + heatmap + SSIM/PSNR
python -B -m larp_qa.cli visual-diff --base <base.png> --head <head.png> --out <diff-4x.png> --zoom 4 --json

# Outside-git PR evidence bundle (PR_EVIDENCE.md + 4x NN crops; refuses inside any .git worktree)
python -B -m larp_qa.cli pr-package --base <base-run-dir> --head <head-run-dir> --out-dir <outside-git-dir> --json

# Upstream GitHub PR/issue reviewer reply & approval watcher (cached offline or live via gh CLI)
python -B -m larp_qa.cli pr-watch --repo larpcity/larp --json

# Play log DRED / crash / preparing / non-prep CPU / shared+VRAM creep triage
python -B -m larp_qa.cli triage <run-dir> --json

# Non-intrusive Co-Pilot capture on a running process (never kills/restarts or steals focus)
python -B -m larp_qa.cli copilot-capture --scene night-shoreline --seconds 15 --frames 5 --stretch 10 --beep --out-dir <out-dir> --json

# Read-only save-slot fixture snapshot & SHA-256 integrity verification
python -B -m larp_qa.cli fixture-snapshot --name night-shoreline --data-dir <data-dir> --fixtures-root <fixtures-dir> --json
python -B -m larp_qa.cli fixture-list --fixtures-root <fixtures-dir> --json

# Automated visual regression gate (numeric sort, dark-frame skip, (A)/(B)/(C) scorers)
python -B -m larp_qa.cli visual-gate <run-dir> --max-images 5 --json

# Cross-platform zero-D3D12-hook Visual QA sidecar (Windows GDI / Linux Wayland grim & X11; live overlay or silent A-B-A)
python -B -m larp_qa.cli visual-sidecar --mode auto --scene night-shoreline --build-tag v0.4.3 --run-dir <run-dir> --oneshot --json

# Generate unattended LARP_INPUT_SCRIPT (boot press-A + zero-net anti-orbit keepalive) & run Linux/Proton A-B-A
python -B -m larp_qa.cli input-script --out <script.txt> --press-a-times 25,35,45,55,65 --json
./scripts/proton-ab-bench.sh --launch-script <launch.sh> --base-bin <base-dir> --head-bin <head-dir> --input-script auto --auto-3d --dry-run

# Sealed build verification, clean-room scrub check & PR/release copy lint (plus loopback POST /api/copy-lint & GET /api/agent/{manifest,snapshot})
python -B -m larp_qa.cli seal-check <seal-dir> --mimalloc-policy allow --json
python -B -m larp_qa.cli scrub-check . --json
python -B -m larp_qa.cli copy-lint <notes.md> --profile pr_and_dev --json
```

## Generic MCP Server (12 Stdio Tools)

Start the pure-stdlib JSON-RPC 2.0 MCP server (`protocolVersion: "2024-11-05"`):

```powershell
python -B -m larp_qa.cli mcp
```

Exposed tools:
- `larp_qa_health`
- `larp_qa_seal_check`
- `larp_qa_scrub_check`
- `larp_qa_triage_run`
- `larp_qa_compare_runs`
- `larp_qa_bisect`
- `larp_qa_visual_gate`
- `larp_qa_visual_diff`
- `larp_qa_inspect_passes`
- `larp_qa_pr_watch`
- `larp_qa_copilot_control`
- `larp_qa_copy_lint`

## License

`GPL-3.0-or-later` — see `LICENSE`.
