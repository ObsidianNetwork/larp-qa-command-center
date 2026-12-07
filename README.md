# larp-qa-command-center

Title-agnostic QA CLI, PresentMon 2.x before/after frame-pacing comparator, visual regression gate, log/DRED triager, Co-Pilot capture & fixture manager, intermediate framebuffer pass viewer, and localhost 5-tab dashboard designed for `larpcity/larp` PR verification (`AGENTS.md` / `CONTRIBUTING.md`).

## 1-Click Localhost Dashboard

```powershell
# Uses portable relative defaults (.\qa-data\{builds,fixtures,copilot}), or override via env/flags:
.\start-dashboard.ps1
# Or with explicit directories / LARP_QA_* environment variables:
.\start-dashboard.ps1 -BuildsDir <builds-dir> -FixturesDir <fixtures-dir> -CopilotDir <copilot-dir> -Port 8765
# Env overrides: LARP_QA_BUILDS_DIR, LARP_QA_FIXTURES_DIR, LARP_QA_COPILOT_DIR
# Opens on http://127.0.0.1:8765 (strict loopback-only; Host + same-origin POST + path-containment guards)
```

### 5 Dashboard Tabs (`v0.2.1`)
1. **Builds & Seals** — Discovers sealed `larp-seal.json` builds, SHA-256 verification, `mimalloc` policy, and `shader-replace` counts (mtime-cached).
2. **Before / After Bench** — Interactive `GET /api/compare` baseline-vs-head PresentMon diff table, copy-paste Markdown PR table, `p50`/`p90`/`p99`/`p999`/`ft_max` badges, and mtime-cached `/api/runs` supporting external `--runs-dir` (`LARP_QA_RUNS_DIR`).
3. **Visual Gate** — Numeric-sorted, boot-black-filtered Artifact `(A)`/`(B)`/`(C)` scores with live thumbnail gallery and `10x` brightness-stretch toggle.
4. **Live Co-Pilot** — One-click non-intrusive 15s capture (`--stretch 1|5|10`, `--beep`), preset env helper (`LARP_RR=1`, `LARP_ANISO_16`, toggles-off), Waypoint JSON bookmarks (`/api/copilot/waypoints`), allowlisted `live_ctrl.ini` writer (`/api/copilot/live-ctrl`), `<100 ms` `passes_now` trigger (`/api/copilot/passes-now`), and SHA-256 verified fixture manager.
5. **Pass Inspector** — Side-by-side raw vs intermediate buffer viewer (`PRB1`/`.raw`/`.png`: `raw`, `tonemap`, `heatmap`, `depth`, `mv`, `r11g11b10` `DXGI_FORMAT_R11G11B10_FLOAT` HDR) with a `1x`–`10x` stretch slider and shader-hash pass metadata table.

## Dashboard Screenshots

*Rendered from synthetic clean-room test patterns and `PRB1` buffers (zero title frames):*

![Before / After Bench Comparison](docs/screenshots/compare-ab.png)
![Pass Inspector — HDR R11G11B10 Tonemap](docs/screenshots/pass-inspector-hdr.png)
![Pass Inspector — Motion Vectors](docs/screenshots/pass-inspector-mv.png)

## CLI Quickstart

```powershell
# PresentMon 2.x before/after frame-time p99/p999 & hitch comparison (Markdown PR table)
python -B -m larp_qa.cli compare --base <base-run-dir> --head <head-run-dir> --from-s 60 --markdown

# Non-intrusive Co-Pilot capture on a running larp.exe (never kills/restarts or steals focus)
python -B -m larp_qa.cli copilot-capture --scene night-shoreline --seconds 15 --frames 5 --stretch 10 --beep --out-dir <out-dir> --json

# Read-only save-slot fixture snapshot & SHA-256 integrity verification
python -B -m larp_qa.cli fixture-snapshot --name night-shoreline --data-dir <data-dir> --fixtures-root <fixtures-dir> --json
python -B -m larp_qa.cli fixture-list --fixtures-root <fixtures-dir> --json

# Automated visual regression gate (numeric sort, dark-frame skip, (A)/(B)/(C) scorers)
python -B -m larp_qa.cli visual-gate <run-dir> --max-images 5 --json

# Play log DRED / crash / telemetry triage
python -B -m larp_qa.cli triage <run-dir> --json

# Sealed build verification with configurable mimalloc policy (forbid|allow|require)
python -B -m larp_qa.cli seal-check <seal-dir> --mimalloc-policy allow --json

# Pre-publish clean-room scrub check (0 forbidden binaries, paths, secrets, or title artifacts)
python -B -m larp_qa.cli scrub-check . --json
```

## License

`GPL-3.0-or-later` — see `LICENSE`.
