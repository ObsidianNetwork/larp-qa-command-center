#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PY_BIN="${LARP_QA_PYTHON:-$(command -v python3 || command -v python || true)}"
if [[ -z "$PY_BIN" ]]; then
  printf 'error: python3/python not found on PATH; install Python 3.11+ first.\n' >&2
  exit 1
fi

LAUNCH_SCRIPT="${LARP_QA_LAUNCH_SCRIPT:-}"
BASE_BIN_ARG="${LARP_BASE_BIN:-}"
HEAD_BIN_ARG="${LARP_HEAD_BIN:-}"
BASE_CACHE_DIR=""
HEAD_CACHE_DIR=""
BASE_DATA_DIR=""
HEAD_DATA_DIR=""
WINEPREFIX_ARG="${WINEPREFIX:-}"
BASE_SEAL_ARG=""
HEAD_SEAL_ARG=""
CONSOLE="${LARP_CONSOLE:-series-s}"
STREAM_BUDGET="${LARP_STREAM_BUDGET:-default}"
CARD_BUDGET="${LARP_CARD_BUDGET:-default}"
INPUT_SCRIPT_ARG="none"
PRESS_A_TIMES="25,35,45,55,65,75"
WAIT_3D_DRAWS=0
WAIT_3D_TIMEOUT=300
DURATION=120
ROUNDS=1
FROM_S=60
AUTO_3D=0
COOLDOWN=0
NO_GAMEMODE=0
DRY_RUN=0
TAG="proton-ab-$(date -u +%Y%m%d-%H%M%S)"
QA_RUNS_ROOT="${LARP_QA_RUNS_DIR:-$REPO_ROOT/qa-data/runs}"
MANGOHUD_LOGS_ROOT="${LARP_MANGOHUD_LOGS:-$REPO_ROOT/qa-data/mangohud-logs}"
BASE_ENVS=()
HEAD_ENVS=()

usage() {
  cat <<'EOF'
Usage: proton-ab-bench.sh [options]

Title-agnostic, unattended Linux/Proton interleaved A-B-A benchmark runner.
Runs legs in A-B-A order (base -> head -> base), isolates each leg's play.log
and MangoHud CSV into <runs-dir>/<tag>-leg-<N>-<base|head>/, and executes
larp_qa.cli triage + ab-compare --aba-interleave.

Required (via flags or env):
  --launch-script <path>         Path to Proton launch wrapper (or LARP_QA_LAUNCH_SCRIPT)
  --base-bin <dir|exe>           Baseline binary directory or executable (or LARP_BASE_BIN)
  --head-bin <dir|exe>           Candidate binary directory or executable (or LARP_HEAD_BIN)

Options:
  --base-cache-dir <dir>         Isolated shader/pipeline cache dir for base legs
  --head-cache-dir <dir>         Isolated shader/pipeline cache dir for head legs
  --base-data-dir <dir>          Isolated title data dir for base legs
  --head-data-dir <dir>          Isolated title data dir for head legs
  --wineprefix <dir>             Pin WINEPREFIX across all legs
  --base-seal <path>             Override base seal directory or larp-seal.json path
  --head-seal <path>             Override head seal directory or larp-seal.json path
  --base-env <KEY=VAL>           Extra env var for base legs only (repeatable)
  --head-env <KEY=VAL>           Extra env var for head legs only (repeatable)
  --console <profile>            Console profile passed to launch wrapper (default: series-s)
  --stream-budget <MB|default>   Stream budget in MB or "default" (default: default)
  --card-budget <MB|default>     Card VRAM budget in MB or "default" (default: default)
  --input-script <auto|none|path> Unattended LARP_INPUT_SCRIPT mode or file path (default: none)
  --press-a-times <csv>          Boot 'press A' timestamps in seconds for --input-script auto
  --wait-3d-draws <N>            Wait for 3 heartbeats with draws/frame >= N and 0 being made
  --wait-3d-timeout <seconds>    Upper bound in seconds waiting for 3D readiness (default: 300)
  --duration <seconds>           Per-leg capture duration in seconds (default: 120)
  --rounds <N>                   Number of A-B-A brackets (default: 1)
  --from-s <seconds>             Warmup seconds skipped by ab-compare (default: 60)
  --auto-3d                      Pass --auto-3d to larp_qa.cli ab-compare
  --cooldown <seconds>           Cooldown seconds between legs (default: 0)
  --no-gamemode                  Pass --no-gamemode to launch wrapper
  --runs-dir <dir>               Output root for per-leg run dirs & summaries
  --mangohud-dir <dir>           Root directory for MangoHud CSV capture
  --tag <name>                   Run tag prefix (default: proton-ab-<UTC timestamp>)
  --dry-run                      Print resolved leg plan and commands without launching
  -h, --help                     Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --launch-script) LAUNCH_SCRIPT="$2"; shift 2 ;;
    --base-bin) BASE_BIN_ARG="$2"; shift 2 ;;
    --head-bin) HEAD_BIN_ARG="$2"; shift 2 ;;
    --base-cache-dir) BASE_CACHE_DIR="$2"; shift 2 ;;
    --head-cache-dir) HEAD_CACHE_DIR="$2"; shift 2 ;;
    --base-data-dir) BASE_DATA_DIR="$2"; shift 2 ;;
    --head-data-dir) HEAD_DATA_DIR="$2"; shift 2 ;;
    --wineprefix) WINEPREFIX_ARG="$2"; shift 2 ;;
    --base-seal) BASE_SEAL_ARG="$2"; shift 2 ;;
    --head-seal) HEAD_SEAL_ARG="$2"; shift 2 ;;
    --base-env)
      [[ "$2" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] || { printf 'error: invalid --base-env "%s"\n' "$2" >&2; exit 1; }
      BASE_ENVS+=("$2"); shift 2 ;;
    --head-env)
      [[ "$2" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] || { printf 'error: invalid --head-env "%s"\n' "$2" >&2; exit 1; }
      HEAD_ENVS+=("$2"); shift 2 ;;
    --console) CONSOLE="$2"; shift 2 ;;
    --stream-budget) STREAM_BUDGET="$2"; shift 2 ;;
    --card-budget) CARD_BUDGET="$2"; shift 2 ;;
    --input-script) INPUT_SCRIPT_ARG="$2"; shift 2 ;;
    --press-a-times) PRESS_A_TIMES="$2"; shift 2 ;;
    --wait-3d-draws) WAIT_3D_DRAWS="$2"; shift 2 ;;
    --wait-3d-timeout) WAIT_3D_TIMEOUT="$2"; shift 2 ;;
    --duration) DURATION="$2"; shift 2 ;;
    --rounds) ROUNDS="$2"; shift 2 ;;
    --from-s) FROM_S="$2"; shift 2 ;;
    --auto-3d) AUTO_3D=1; shift ;;
    --cooldown) COOLDOWN="$2"; shift 2 ;;
    --no-gamemode) NO_GAMEMODE=1; shift ;;
    --runs-dir) QA_RUNS_ROOT="$2"; shift 2 ;;
    --mangohud-dir) MANGOHUD_LOGS_ROOT="$2"; shift 2 ;;
    --tag) TAG="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'error: unknown option: %s\n' "$1" >&2; usage >&2; exit 1 ;;
  esac
done

abspath() {
  if command -v realpath >/dev/null 2>&1; then
    realpath -m "$1"
  else
    readlink -f "$1" 2>/dev/null || printf '%s\n' "$1"
  fi
}

to_wine_path() {
  local abs
  abs="$(abspath "$1")"
  printf 'Z:%s\n' "${abs//\//\\}"
}

[[ -n "$LAUNCH_SCRIPT" ]] || { printf 'error: --launch-script (or LARP_QA_LAUNCH_SCRIPT) is required.\n' >&2; exit 1; }
[[ -n "$BASE_BIN_ARG" ]] || { printf 'error: --base-bin (or LARP_BASE_BIN) is required.\n' >&2; exit 1; }
[[ -n "$HEAD_BIN_ARG" ]] || { printf 'error: --head-bin (or LARP_HEAD_BIN) is required.\n' >&2; exit 1; }

LAUNCH_SCRIPT="$(abspath "$LAUNCH_SCRIPT")"
[[ -f "$LAUNCH_SCRIPT" ]] || { printf 'error: launch script not found: %s\n' "$LAUNCH_SCRIPT" >&2; exit 1; }

[[ "$DURATION" =~ ^[1-9][0-9]*$ ]] || { printf 'error: invalid --duration "%s"\n' "$DURATION" >&2; exit 1; }
[[ "$ROUNDS" =~ ^[1-9][0-9]*$ ]] || { printf 'error: invalid --rounds "%s"\n' "$ROUNDS" >&2; exit 1; }
[[ "$COOLDOWN" =~ ^[0-9]+$ ]] || { printf 'error: invalid --cooldown "%s"\n' "$COOLDOWN" >&2; exit 1; }
[[ "$WAIT_3D_DRAWS" =~ ^[0-9]+$ ]] || { printf 'error: invalid --wait-3d-draws "%s"\n' "$WAIT_3D_DRAWS" >&2; exit 1; }
[[ "$WAIT_3D_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || { printf 'error: invalid --wait-3d-timeout "%s"\n' "$WAIT_3D_TIMEOUT" >&2; exit 1; }
[[ "$FROM_S" =~ ^[0-9]+([.][0-9]+)?$ ]] || { printf 'error: invalid --from-s "%s"\n' "$FROM_S" >&2; exit 1; }
[[ "$TAG" =~ ^[A-Za-z0-9._-]+$ ]] || { printf 'error: invalid --tag "%s"\n' "$TAG" >&2; exit 1; }
[[ "$PRESS_A_TIMES" =~ ^[0-9]+([.][0-9]+)?(,[0-9]+([.][0-9]+)?)*$ ]] || { printf 'error: invalid --press-a-times "%s"\n' "$PRESS_A_TIMES" >&2; exit 1; }

resolve_bin() {
  local input="$1" label="$2" exe dir seal=""
  if [[ -d "$input" ]]; then
    dir="$(abspath "$input")"
    exe="$dir/larp.exe"
  else
    exe="$(abspath "$input")"
    dir="$(dirname "$exe")"
  fi
  [[ -f "$exe" ]] || { printf 'error: %s executable not found at %s\n' "$label" "$exe" >&2; exit 1; }
  if [[ -f "$dir/larp-seal.json" ]]; then
    seal="$dir/larp-seal.json"
  elif [[ -f "$(dirname "$dir")/larp-seal.json" ]]; then
    seal="$(dirname "$dir")/larp-seal.json"
  fi
  printf '%s|%s|%s\n' "$exe" "$dir" "$seal"
}

IFS='|' read -r BASE_EXE BASE_DIR BASE_SEAL <<< "$(resolve_bin "$BASE_BIN_ARG" "base")"
IFS='|' read -r HEAD_EXE HEAD_DIR HEAD_SEAL <<< "$(resolve_bin "$HEAD_BIN_ARG" "head")"
if [[ -n "$BASE_SEAL_ARG" ]]; then
  BASE_SEAL="$(abspath "$BASE_SEAL_ARG")"
  [[ -e "$BASE_SEAL" ]] || { printf 'error: --base-seal not found: %s\n' "$BASE_SEAL" >&2; exit 1; }
fi
if [[ -n "$HEAD_SEAL_ARG" ]]; then
  HEAD_SEAL="$(abspath "$HEAD_SEAL_ARG")"
  [[ -e "$HEAD_SEAL" ]] || { printf 'error: --head-seal not found: %s\n' "$HEAD_SEAL" >&2; exit 1; }
fi

QA_RUNS_ROOT="$(abspath "$QA_RUNS_ROOT")"
MANGOHUD_LOGS_ROOT="$(abspath "$MANGOHUD_LOGS_ROOT")"
SUMMARY_JSON="$QA_RUNS_ROOT/${TAG}-ab-summary.json"
SUMMARY_MD="$QA_RUNS_ROOT/${TAG}-ab-summary.md"

RESOLVED_INPUT_SCRIPT=""
if [[ "$INPUT_SCRIPT_ARG" == "auto" ]]; then
  RESOLVED_INPUT_SCRIPT="$QA_RUNS_ROOT/${TAG}-input-script.txt"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    mkdir -p "$QA_RUNS_ROOT"
    KEEPALIVE_START="$("$PY_BIN" - "$PRESS_A_TIMES" <<'PY'
import sys
vals = [float(x.strip()) for x in sys.argv[1].split(",") if x.strip()]
print(f"{(max(vals) if vals else 0.0) + 10.0:g}")
PY
)"
    KEEPALIVE_END="$(( WAIT_3D_TIMEOUT + DURATION + 120 ))"
    [[ "$KEEPALIVE_END" -lt 900 ]] && KEEPALIVE_END=900
    PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PY_BIN" -B -m larp_qa.cli input-script \
      --out "$RESOLVED_INPUT_SCRIPT" \
      --press-a-times "$PRESS_A_TIMES" \
      --keepalive-start-s "$KEEPALIVE_START" \
      --keepalive-end-s "$KEEPALIVE_END" \
      --interval-s 6.0 >/dev/null
  fi
elif [[ "$INPUT_SCRIPT_ARG" != "none" ]]; then
  RESOLVED_INPUT_SCRIPT="$(abspath "$INPUT_SCRIPT_ARG")"
  [[ -f "$RESOLVED_INPUT_SCRIPT" ]] || { printf 'error: input script not found: %s\n' "$RESOLVED_INPUT_SCRIPT" >&2; exit 1; }
fi

LEG_ROLES=()
for ((r = 1; r <= ROUNDS; r++)); do
  LEG_ROLES+=("base" "head" "base")
done
TOTAL_LEGS="${#LEG_ROLES[@]}"

cat <<EOF
Proton A-B-A Benchmark Plan
  tag:            $TAG
  launch_script:  $LAUNCH_SCRIPT
  base_exe:       $BASE_EXE
  head_exe:       $HEAD_EXE
  base_seal:      ${BASE_SEAL:-none}
  head_seal:      ${HEAD_SEAL:-none}
  base_cache_dir: ${BASE_CACHE_DIR:-inherited}
  head_cache_dir: ${HEAD_CACHE_DIR:-inherited}
  base_data_dir:  ${BASE_DATA_DIR:-inherited}
  head_data_dir:  ${HEAD_DATA_DIR:-inherited}
  wineprefix:     ${WINEPREFIX_ARG:-inherited}
  console:        $CONSOLE
  stream_budget:  $STREAM_BUDGET
  card_budget:    $CARD_BUDGET
  input_script:   $INPUT_SCRIPT_ARG${RESOLVED_INPUT_SCRIPT:+ ($RESOLVED_INPUT_SCRIPT)}
  wait_3d_draws:  $WAIT_3D_DRAWS (timeout=${WAIT_3D_TIMEOUT}s)
  duration_s:     $DURATION
  from_s:         $FROM_S
  auto_3d:        $AUTO_3D
  cooldown_s:     $COOLDOWN
  no_gamemode:    $NO_GAMEMODE
  rounds:         $ROUNDS ($TOTAL_LEGS interleaved legs)
  summary_json:   $SUMMARY_JSON
  summary_md:     $SUMMARY_MD
EOF

LEG_DIRS=()

run_leg() {
  local leg_idx="$1" role="$2"
  local exe_path bin_dir leg_name leg_dir mh_dir mh_cfg leg_log launch_out
  local leg_cache_dir="" leg_data_dir="" abs_cache wine_cache abs_data wine_data wine_script
  local -a launch_args=("--console" "$CONSOLE" "--no-tail")
  local -a iso_envs=() role_envs=()

  if [[ "$role" == "base" ]]; then
    exe_path="$BASE_EXE"; bin_dir="$BASE_DIR"
    leg_cache_dir="$BASE_CACHE_DIR"; leg_data_dir="$BASE_DATA_DIR"
    [[ "${#BASE_ENVS[@]}" -gt 0 ]] && role_envs=("${BASE_ENVS[@]}")
  else
    exe_path="$HEAD_EXE"; bin_dir="$HEAD_DIR"
    leg_cache_dir="$HEAD_CACHE_DIR"; leg_data_dir="$HEAD_DATA_DIR"
    [[ "${#HEAD_ENVS[@]}" -gt 0 ]] && role_envs=("${HEAD_ENVS[@]}")
  fi

  [[ "$STREAM_BUDGET" != "default" ]] && launch_args+=("--stream-budget" "$STREAM_BUDGET")
  [[ "$CARD_BUDGET" != "default" ]] && launch_args+=("--card-budget" "$CARD_BUDGET")
  [[ "$NO_GAMEMODE" -eq 1 ]] && launch_args+=("--no-gamemode")

  if [[ -n "$leg_cache_dir" ]]; then
    abs_cache="$(abspath "$leg_cache_dir")"
    wine_cache="$(to_wine_path "$abs_cache")"
    iso_envs+=(
      "LARP_LINUX_CACHE=$abs_cache"
      "LARP_CACHE_DIR=$wine_cache"
      "__GL_SHADER_DISK_CACHE_PATH=$abs_cache/gl-shader-cache"
      "DXVK_STATE_CACHE_PATH=$abs_cache/dxvk"
      "VKD3D_SHADER_CACHE_PATH=$abs_cache/vkd3d"
    )
  fi
  if [[ -n "$leg_data_dir" ]]; then
    abs_data="$(abspath "$leg_data_dir")"
    wine_data="$(to_wine_path "$abs_data/data")"
    iso_envs+=("LARP_LINUX_DATA=$abs_data" "LARP_DATA_DIR=$wine_data")
  fi
  if [[ -n "$WINEPREFIX_ARG" ]]; then
    iso_envs+=("WINEPREFIX=$(abspath "$WINEPREFIX_ARG")")
  fi
  if [[ -n "$RESOLVED_INPUT_SCRIPT" ]]; then
    wine_script="$(to_wine_path "$RESOLVED_INPUT_SCRIPT")"
    iso_envs+=("LARP_LINUX_INPUT_SCRIPT=$RESOLVED_INPUT_SCRIPT" "LARP_INPUT_SCRIPT=$wine_script")
  fi

  leg_name="${TAG}-leg-${leg_idx}-${role}"
  leg_dir="$QA_RUNS_ROOT/$leg_name"
  mh_dir="$MANGOHUD_LOGS_ROOT/$TAG/leg-${leg_idx}-${role}"
  leg_log="$leg_dir/play.log"
  launch_out="$leg_dir/launch-stdout.log"
  mh_cfg="output_folder=$mh_dir,log_interval=0,autostart_log=2,toggle_logging=Shift_L+F2,fps,frametime,frame_timing,cpu_stats,gpu_stats,vram,ram"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '  [Leg %d/%d: %s]\n' "$leg_idx" "$TOTAL_LEGS" "$role"
    printf '    leg_dir:    %s\n' "$leg_dir"
    printf '    mangohud:   %s\n' "$mh_dir"
    printf '    env:        LARP_BIN_DIR=%s LARP_EXE=%s %s %s\n' "$bin_dir" "$exe_path" "${iso_envs[*]:-}" "${role_envs[*]:-}"
    printf '    command:    %s %s\n' "$LAUNCH_SCRIPT" "${launch_args[*]}"
    LEG_DIRS+=("$leg_dir")
    return 0
  fi

  mkdir -p "$leg_dir" "$mh_dir"
  : > "$leg_log"

  printf '==> Running leg %d/%d (%s): %s\n' "$leg_idx" "$TOTAL_LEGS" "$role" "$leg_name"
  set +e
  env \
    LARP_BIN_DIR="$bin_dir" \
    LARP_EXE="$exe_path" \
    LARP_LINUX_LOG="$leg_log" \
    MANGOHUD_CONFIG="$mh_cfg" \
    ${iso_envs[@]+"${iso_envs[@]}"} \
    ${role_envs[@]+"${role_envs[@]}"} \
    "$PY_BIN" - "$DURATION" "$launch_out" "$leg_log" "$WAIT_3D_DRAWS" "$WAIT_3D_TIMEOUT" "$LAUNCH_SCRIPT" "${launch_args[@]}" <<'PY'
import os, re, signal, subprocess, sys, time
dur = int(sys.argv[1])
out_path = sys.argv[2]
play_log_path = sys.argv[3]
wait_draws = int(sys.argv[4])
wait_timeout = int(sys.argv[5])
cmd = sys.argv[6:]
hb_re = re.compile(r"(\d+)\s+draws/frame\b.*?\((\d+)\s+being\s+made\)", re.IGNORECASE)

with open(out_path, "wb") as f:
    proc = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    if wait_draws > 0:
        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                sys.exit(rc)
            streak = 0
            if os.path.isfile(play_log_path):
                try:
                    with open(play_log_path, "r", encoding="utf-8", errors="replace") as pf:
                        for line in pf:
                            m = hb_re.search(line)
                            if not m:
                                continue
                            if int(m.group(1)) >= wait_draws and int(m.group(2)) == 0:
                                streak += 1
                            else:
                                streak = 0
                except OSError:
                    streak = 0
            if streak >= 3:
                break
            time.sleep(1.0)
    try:
        rc = proc.wait(timeout=dur)
        sys.exit(rc)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        sys.exit(124)
PY
  set -e

  if pgrep -f 'larp\.exe' >/dev/null 2>&1; then
    pkill -TERM -f 'larp\.exe' 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      pgrep -f 'larp\.exe' >/dev/null 2>&1 || break
      sleep 1
    done
    pgrep -f 'larp\.exe' >/dev/null 2>&1 && pkill -KILL -f 'larp\.exe' 2>/dev/null || true
  fi

  local csv
  for csv in "$mh_dir"/*.csv; do
    [[ -f "$csv" ]] || continue
    [[ "$csv" == *_summary.csv ]] && continue
    ln -sf "$csv" "$leg_dir/$(basename "$csv")"
  done

  PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PY_BIN" -B -m larp_qa.cli triage "$leg_dir" --json > "$leg_dir/triage.json"
  LEG_DIRS+=("$leg_dir")
}

for ((i = 0; i < TOTAL_LEGS; i++)); do
  run_leg "$((i + 1))" "${LEG_ROLES[$i]}"
  if [[ "$DRY_RUN" -eq 0 && "$COOLDOWN" -gt 0 && $((i + 1)) -lt "$TOTAL_LEGS" ]]; then
    sleep "$COOLDOWN"
  fi
done

if [[ "$DRY_RUN" -eq 1 ]]; then
  for ((r = 0; r < ROUNDS; r++)); do
    a1="${LEG_DIRS[$((r * 3))]}"
    b1="${LEG_DIRS[$((r * 3 + 1))]}"
    a2="${LEG_DIRS[$((r * 3 + 2))]}"
    printf '  [Round %d/%d A-B-A Compare]\n' "$((r + 1))" "$ROUNDS"
    printf '    command:    PYTHONPATH="%s/src" %s -B -m larp_qa.cli ab-compare --base "%s" --head "%s" --base2 "%s" --aba-interleave --from-s "%s"%s%s%s --out-dir "%s/%s-round-%d" --json\n' \
      "$REPO_ROOT" "$PY_BIN" "$a1" "$b1" "$a2" "$FROM_S" \
      "$([[ "$AUTO_3D" -eq 1 ]] && echo " --auto-3d")" \
      "${BASE_SEAL:+ --base-seal \"$BASE_SEAL\"}" \
      "${HEAD_SEAL:+ --head-seal \"$HEAD_SEAL\"}" \
      "$QA_RUNS_ROOT" "$TAG" "$((r + 1))"
  done
  printf 'Dry-run complete (zero processes launched).\n'
  exit 0
fi

ROUND_JSONS=()
for ((r = 0; r < ROUNDS; r++)); do
  a1="${LEG_DIRS[$((r * 3))]}"
  b1="${LEG_DIRS[$((r * 3 + 1))]}"
  a2="${LEG_DIRS[$((r * 3 + 2))]}"
  round_out="$QA_RUNS_ROOT/${TAG}-round-$((r + 1))"
  mkdir -p "$round_out"
  ab_args=(ab-compare --base "$a1" --head "$b1" --base2 "$a2" --aba-interleave --from-s "$FROM_S" --out-dir "$round_out" --json)
  [[ "$AUTO_3D" -eq 1 ]] && ab_args+=(--auto-3d)
  [[ -n "$BASE_SEAL" ]] && ab_args+=(--base-seal "$BASE_SEAL")
  [[ -n "$HEAD_SEAL" ]] && ab_args+=(--head-seal "$HEAD_SEAL")
  PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PY_BIN" -B -m larp_qa.cli "${ab_args[@]}" > "$round_out/ab-compare.json"
  ROUND_JSONS+=("$round_out/ab-compare.json")
done

"$PY_BIN" - "$SUMMARY_JSON" "$SUMMARY_MD" "$TAG" "$CONSOLE" "$STREAM_BUDGET" "$DURATION" "$FROM_S" "$AUTO_3D" "$INPUT_SCRIPT_ARG" "$RESOLVED_INPUT_SCRIPT" "$PRESS_A_TIMES" "$BASE_EXE" "$HEAD_EXE" "${ROUND_JSONS[@]}" <<'PY'
import json
import sys
from pathlib import Path

summary_json = Path(sys.argv[1])
summary_md = Path(sys.argv[2])
tag, console, stream_budget, duration, from_s, auto_3d_raw, input_mode, input_script, press_a_times, base_exe, head_exe = sys.argv[3:14]
auto_3d = auto_3d_raw == "1"
round_paths = [Path(p) for p in sys.argv[14:]]

rounds = []
md_lines = [
    f"# Proton A-B-A Benchmark Summary (`{tag}`)",
    "",
    f"- **Console:** `{console}` (`--stream-budget {stream_budget}`)",
    f"- **Duration / Warmup:** `{duration}s` per leg, `--from-s {from_s}s` (`auto_3d={auto_3d}`)",
    f"- **Input Script:** `{input_mode}` ({input_script or 'none'}; press_a=`{press_a_times}`)",
    f"- **Base:** `{base_exe}`",
    f"- **Head:** `{head_exe}`",
    "",
]

for idx, rp in enumerate(round_paths, start=1):
    data = json.loads(rp.read_text(encoding="utf-8"))
    verdict = data.get("verdict", {})
    aba = data.get("aba") or {}
    rounds.append({
        "round": idx,
        "verdict": verdict.get("verdict"),
        "reasons": verdict.get("reasons", []),
        "bimodal_control": aba.get("bimodal_control"),
        "verdict_vs_base1": aba.get("verdict_vs_base1"),
        "verdict_vs_base2": aba.get("verdict_vs_base2"),
        "ab_compare_json": str(rp),
    })
    md_lines.extend([
        f"## Round {idx}: Verdict `{verdict.get('verdict')}`",
        f"- **vs Base1:** `{aba.get('verdict_vs_base1')}` | **vs Base2:** `{aba.get('verdict_vs_base2')}` | **Bimodal Control:** `{aba.get('bimodal_control')}`",
        f"- **Reasons:** {', '.join(verdict.get('reasons') or ['none'])}",
        "",
    ])

summary_json.write_text(
    json.dumps({
        "schema": 1,
        "tag": tag,
        "console": console,
        "stream_budget": stream_budget,
        "duration_s": int(duration),
        "from_s": float(from_s),
        "auto_3d": auto_3d,
        "input_script_mode": input_mode,
        "input_script": input_script or None,
        "press_a_times": press_a_times,
        "base_exe": base_exe,
        "head_exe": head_exe,
        "rounds": rounds,
    }, indent=2) + "\n",
    encoding="utf-8",
)
summary_md.write_text("\n".join(md_lines), encoding="utf-8")
PY

printf 'Summary written:\n  %s\n  %s\n' "$SUMMARY_JSON" "$SUMMARY_MD"
