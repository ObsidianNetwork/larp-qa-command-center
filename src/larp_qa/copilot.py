"""Title-agnostic Co-Pilot Capture and Save-Slot Fixture Snapshots for `larp-qa-command-center`.

- `copilot_capture`: attaches to a running `larp.exe` PID without stealing input or killing it,
  captures PresentMon CSV + evenly-spaced window PNGs (`PrintWindow`), tails optional log/telemetry,
  runs `visual_gate` + PresentMon stats, and writes `copilot_summary.json`.
- `fixture_snapshot`: read-only copies save/profile files from `--data-dir` into `<fixtures_root>/<name>/`
  with a SHA-256 `manifest.json` (never mutates `--data-dir`).
- `fixture_list`: lists saved fixtures and verifies every manifest SHA-256 digest.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics as st
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Iterator

if os.name == "nt":
    from ctypes import wintypes
else:
    wintypes = None  # type: ignore[assignment]

from larp_qa import log_metrics, presentmon, visual_gate

_SCENE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_SUBPROC_WIN_KWARGS: dict[str, Any] = {"creationflags": _CREATE_NO_WINDOW} if os.name == "nt" else {}
_PW_RENDERFULLCONTENT = 0x00000002
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


@contextmanager
def _display_wake_lock(
    enabled: bool = True,
    set_state_fn: Callable[[int], int] | None = None,
) -> Iterator[None]:
    """Hold a display/system wake lock across unattended GPU batches and restore on exit."""
    if not enabled:
        yield
        return
    setter = set_state_fn
    if setter is None and os.name == "nt":
        k32 = ctypes.windll.kernel32
        k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        k32.SetThreadExecutionState.restype = wintypes.DWORD
        setter = k32.SetThreadExecutionState
    if setter is None:
        yield
        return
    setter(_ES_CONTINUOUS | _ES_DISPLAY_REQUIRED | _ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        setter(_ES_CONTINUOUS)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_presentmon_exe(repo_root: Path | None = None) -> Path | None:
    env_pm = os.environ.get("LARP_PRESENTMON")
    if env_pm:
        ep = Path(env_pm)
        if ep.is_file():
            return ep
    root = repo_root or Path(__file__).resolve().parent.parent.parent
    bin_dir = root / "bin"
    candidates: list[str | Path | None] = [
        bin_dir / "PresentMon-2.6.0-x64.exe",
    ]
    if bin_dir.is_dir():
        candidates.extend(sorted(bin_dir.glob("PresentMon*.exe"), reverse=True))
    candidates.extend([
        shutil.which("PresentMon.exe"),
        shutil.which("PresentMon"),
    ])
    for cand in candidates:
        if cand and Path(cand).is_file():
            return Path(cand)
    return None


def _maybe_beep(enabled: bool, *, freq: int = 880, duration_ms: int = 120) -> None:
    if not enabled or os.name != "nt":
        return
    try:
        import winsound  # noqa: PLC0415

        winsound.Beep(int(freq), int(duration_ms))
    except Exception:
        return


def _write_stretched_png(src_png: Path, dst_png: Path, factor: float) -> bool:
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    with Image.open(src_png) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    stretched = np.clip(arr * float(factor), 0.0, 255.0).astype(np.uint8)
    Image.fromarray(stretched, mode="RGB").save(dst_png)
    return dst_png.is_file()


def _unwrap_int(val: Any) -> int:
    """Coerce an int, numeric string, or PowerShell IntPtr dict (`{'value': N}`) into int."""
    if isinstance(val, dict):
        val = val.get("value", 0)
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def find_running_larp(pid: int | None = None, *, exe_name: str = "larp.exe") -> dict[str, Any] | None:
    """Locate a visible running `larp.exe` / `MiniXS.exe` window/PID on Windows without stealing focus."""
    if os.name != "nt":
        return None
    candidates = [Path(exe_name).stem]
    if exe_name.lower() == "larp.exe":
        candidates.append("MiniXS")
    names_ps = ", ".join(f"'{c}'" for c in candidates)
    ps_cmd = [
        "pwsh", "-NoProfile", "-Command",
        f"Get-Process -Name {names_ps} -ErrorAction SilentlyContinue | "
        "Where-Object { [int64]$_.MainWindowHandle -ne 0 } | "
        "Select-Object Id, @{Name='MainWindowHandle';Expression={[int64]$_.MainWindowHandle}}, MainWindowTitle | ConvertTo-Json -Compress",
    ]
    proc = subprocess.run(ps_cmd, capture_output=True, text=True, check=False, **_SUBPROC_WIN_KWARGS)
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    items = data if isinstance(data, list) else [data]
    for it in items:
        p = _unwrap_int(it.get("Id"))
        h = _unwrap_int(it.get("MainWindowHandle"))
        if not p or not h:
            continue
        if pid is not None and p != int(pid):
            continue
        return {"pid": p, "hwnd": h, "title": str(it.get("MainWindowTitle") or "")}
    return None


def capture_window_png(out_path: Path, *, hwnd: int) -> dict[str, Any]:
    """Capture a window PNG via Win32 `PrintWindow(PW_RENDERFULLCONTENT)` without stealing focus."""
    if os.name != "nt":
        raise RuntimeError("live window capture requires Windows")
    from PIL import Image  # noqa: PLC0415

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
    w = max(1, int(rect.right - rect.left))
    h = max(1, int(rect.bottom - rect.top))

    hdc_win = user32.GetWindowDC(wintypes.HWND(hwnd))
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        if not user32.PrintWindow(wintypes.HWND(hwnd), hdc_mem, _PW_RENDERFULLCONTENT):
            gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_win, 0, 0, 0x00CC0020)

        class _BMIH(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = _BMIH(biSize=ctypes.sizeof(_BMIH), biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path)
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(wintypes.HWND(hwnd), hdc_win)
    return {"ok": True, "path": str(out_path), "size": [w, h]}


def _parse_telemetry_tail(telemetry_path: Path | None) -> dict[str, Any] | None:
    if telemetry_path is None or not telemetry_path.is_file():
        return None
    fps_vals: list[float] = []
    draws_vals: list[float] = []
    vram_vals: list[float] = []
    shared_vals: list[float] = []
    dropped = 0
    for ln in telemetry_path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(rec.get("fps"), (int, float)):
            fps_vals.append(float(rec["fps"]))
        if isinstance(rec.get("draws"), (int, float)):
            draws_vals.append(float(rec["draws"]))
        if isinstance(rec.get("vram_mb"), (int, float)):
            vram_vals.append(float(rec["vram_mb"]))
        if isinstance(rec.get("shared_mb"), (int, float)):
            shared_vals.append(float(rec["shared_mb"]))
        if isinstance(rec.get("dropped"), (int, float)):
            dropped += int(rec["dropped"])
    return {
        "samples": len(fps_vals),
        "fps_med": round(st.median(fps_vals), 2) if fps_vals else None,
        "draws_med": round(st.median(draws_vals), 1) if draws_vals else None,
        "vram_mb_max": round(max(vram_vals), 1) if vram_vals else None,
        "shared_mb_max": round(max(shared_vals), 1) if shared_vals else None,
        "dropped_sum": dropped,
    }


def copilot_capture(
    scene: str,
    *,
    seconds: float = 15.0,
    frames: int = 5,
    out_dir: str | Path,
    pid: int | None = None,
    log_path: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    stretch: int = 1,
    beep: bool = False,
    find_proc_fn: Callable[[int | None], dict[str, Any] | None] = find_running_larp,
    capture_png_fn: Callable[..., dict[str, Any]] = capture_window_png,
    presentmon_exe_fn: Callable[[], Path | None] = _find_presentmon_exe,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Attach to a running `larp.exe` (never killing/restarting it) and capture PresentMon + PNGs + summary."""
    clean_scene = scene.strip()
    if not clean_scene or not _SCENE_RE.match(clean_scene):
        raise ValueError(f"invalid scene name: {scene!r}")
    if seconds <= 0 or seconds > 600:
        raise ValueError(f"seconds out of bounds (0..600]: {seconds}")
    if frames < 1 or frames > 60:
        raise ValueError(f"frames out of bounds [1..60]: {frames}")
    if int(stretch) not in (1, 5, 10):
        raise ValueError(f"invalid stretch {stretch!r}: expected 1, 5, or 10")

    target = find_proc_fn(pid)
    if target is None:
        return {"ok": False, "scene": clean_scene, "error": f"no running larp.exe window found (pid={pid})"}

    out = Path(out_dir)
    cap_dir = out / "captures"
    cap_dir.mkdir(parents=True, exist_ok=True)
    pm_csv = out / "presentmon.csv"

    pm_proc = None
    pm_status = "skipped_not_found"
    pm_exe = presentmon_exe_fn()
    if pm_exe is not None:
        pm_cmd = [
            str(pm_exe),
            "--process_id", str(target["pid"]),
            "--timed", str(int(math.ceil(seconds))),
            "--output_file", str(pm_csv),
            "--terminate_after_timed",
            "--no_console_stats",
        ]
        try:
            pm_proc = popen_fn(pm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_SUBPROC_WIN_KWARGS)
            pm_status = "started"
        except OSError as exc:
            pm_status = f"start_failed:{exc}"

    _maybe_beep(beep, freq=880, duration_ms=100)
    captured: list[str] = []
    stretched_files: list[str] = []
    interval = float(seconds) / float(frames)
    for idx in range(1, int(frames) + 1):
        png_path = cap_dir / f"frame-{idx:03d}.png"
        capture_png_fn(png_path, hwnd=int(target["hwnd"]))
        if png_path.is_file():
            captured.append(png_path.name)
            if int(stretch) > 1:
                st_path = cap_dir / f"stretch{int(stretch)}x_{png_path.name}"
                if _write_stretched_png(png_path, st_path, float(stretch)):
                    stretched_files.append(st_path.name)
        if idx < int(frames):
            sleep_fn(interval)
    _maybe_beep(beep, freq=1320, duration_ms=140)

    if pm_proc is not None:
        try:
            rc = pm_proc.wait(timeout=max(10.0, float(seconds) + 10.0))
            pm_status = f"exited:{rc}"
        except Exception:
            pm_proc.terminate()
            pm_status = "terminated_timeout"

    pm_stats: dict[str, Any] = {"present": False, "frames": 0}
    if pm_csv.is_file():
        rows = presentmon.load_presentmon_csv(pm_csv)
        pm_stats = {"present": True, **presentmon.summarize_rows(rows)}
        pm_stats["gt_200ms_count"] = sum(1 for r in rows if r.get("ft") is not None and float(r["ft"]) >= 200.0)

    vis = visual_gate.score_run_artifacts(out, max_images=int(frames))
    telem = _parse_telemetry_tail(Path(telemetry_path) if telemetry_path else None)
    log_count = len(Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()[-40:]) if (log_path and Path(log_path).is_file()) else 0

    summary: dict[str, Any] = {
        "ok": len(captured) > 0,
        "scene": clean_scene,
        "timestamp_utc": _utc_now(),
        "target": target,
        "seconds": float(seconds),
        "frames_requested": int(frames),
        "frames_captured": len(captured),
        "captured_files": captured,
        "stretch": int(stretch),
        "stretched_files": stretched_files,
        "presentmon_status": pm_status,
        "presentmon": pm_stats,
        "visual_gate": vis,
        "telemetry": telem,
        "log_tail_count": log_count,
    }
    (out / "copilot_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    return summary


def fixture_snapshot(
    name: str,
    data_dir: str | Path,
    *,
    fixtures_root: str | Path,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Read-only copy of save/profile files from `data_dir` into `<fixtures_root>/<name>/` with SHA-256 manifest."""
    clean_name = name.strip()
    if not clean_name or not _SCENE_RE.match(clean_name):
        raise ValueError(f"invalid fixture name: {name!r}")
    src = Path(data_dir).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"source data_dir not found: {src}")
    froot = Path(fixtures_root).resolve()
    dest = (froot / clean_name).resolve()
    if not dest.is_relative_to(froot) or dest == froot:
        raise ValueError(f"refused fixture destination outside fixtures_root: {dest}")
    if dest == src or dest.is_relative_to(src):
        raise ValueError(f"refused fixture destination inside source data_dir: {dest}")

    data_dst = dest / "data"
    if data_dst.exists():
        shutil.rmtree(data_dst)
    data_dst.mkdir(parents=True, exist_ok=True)

    files_meta: list[dict[str, Any]] = []
    total_bytes = 0
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        out_f = data_dst / rel
        out_f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out_f)
        sz = out_f.stat().st_size
        total_bytes += sz
        files_meta.append({"path": rel.as_posix(), "bytes": sz, "sha256": _sha256_file(out_f)})

    manifest = {
        "schema": 1,
        "scene": clean_name,
        "timestamp_utc": _utc_now(),
        "commit_sha": commit_sha,
        "file_count": len(files_meta),
        "total_bytes": total_bytes,
        "files": files_meta,
    }
    manifest_path = dest / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"ok": True, "fixture_dir": str(dest), "manifest_path": str(manifest_path), "manifest": manifest}


def fixture_list(fixtures_root: str | Path) -> dict[str, Any]:
    """List saved fixtures under `fixtures_root` and verify every manifest SHA-256 digest."""
    froot = Path(fixtures_root)
    fixtures: list[dict[str, Any]] = []
    all_ok = True
    if froot.is_dir():
        for mf in sorted(froot.glob("*/manifest.json")):
            fdir = mf.parent
            data_dst = fdir / "data"
            try:
                man = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                all_ok = False
                fixtures.append({"scene": fdir.name, "ok": False, "error": str(exc)})
                continue
            missing: list[str] = []
            mismatches: list[str] = []
            verified = 0
            for entry in man.get("files", []):
                fp = data_dst / entry["path"]
                if not fp.is_file():
                    missing.append(entry["path"])
                elif _sha256_file(fp) != entry["sha256"]:
                    mismatches.append(entry["path"])
                else:
                    verified += 1
            f_ok = not missing and not mismatches
            if not f_ok:
                all_ok = False
            fixtures.append({
                "scene": man.get("scene") or fdir.name,
                "timestamp_utc": man.get("timestamp_utc"),
                "commit_sha": man.get("commit_sha"),
                "file_count": len(man.get("files", [])),
                "verified_files": verified,
                "missing": missing,
                "mismatches": mismatches,
                "ok": f_ok,
            })
    return {"ok": all_ok, "count": len(fixtures), "fixtures": fixtures}


LIVE_CTRL_ALLOWLIST = frozenset({
    "upscaler",
    "upscaler_mode",
    "frame_generation",
    "taa",
    "reflex",
    "nvapi_cvv",
    "aniso_16",
    "dlss_reactive_mask",
    "dlss_mip_bias",
    "rr",
    "dlss_preset",
})
_LIVE_VAL_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def waypoint_save(
    name: str,
    copilot_root: str | Path,
    *,
    cam_pos: list[float] | tuple[float, float, float] | None = None,
    yaw_deg: float = 0.0,
    pitch_deg: float = 0.0,
    fov_deg: float | None = None,
    time_of_day: str | None = None,
    weather: str | None = None,
    fixture: str | None = None,
    notes: str | None = None,
    thumbnail: str | None = None,
) -> dict[str, Any]:
    """Save a validated camera/player waypoint JSON under `<copilot_root>/waypoints/<name>.json`."""
    clean = name.strip()
    if not clean or not _SCENE_RE.match(clean):
        raise ValueError(f"invalid waypoint name: {name!r}")
    wroot = (Path(copilot_root).resolve() / "waypoints").resolve()
    wroot.mkdir(parents=True, exist_ok=True)
    target = (wroot / f"{clean}.json").resolve()
    if not target.is_relative_to(wroot) or target.parent != wroot:
        raise ValueError(f"waypoint path escapes waypoints root: {target}")
    pos = [round(float(x), 4) for x in (cam_pos or [0.0, 0.0, 0.0])][:3]
    if len(pos) != 3:
        raise ValueError("cam_pos must have 3 coordinates [x, y, z]")
    rec: dict[str, Any] = {
        "schema": 1,
        "name": clean,
        "timestamp_utc": _utc_now(),
        "cam_pos": pos,
        "yaw_deg": round(float(yaw_deg), 3),
        "pitch_deg": round(float(pitch_deg), 3),
        "fov_deg": round(float(fov_deg), 2) if fov_deg is not None else None,
        "time_of_day": str(time_of_day).strip()[:32] if time_of_day is not None else None,
        "weather": str(weather).strip()[:32] if weather is not None else None,
        "fixture": str(fixture).strip()[:64] if fixture is not None else None,
        "notes": str(notes).strip()[:200] if notes is not None else None,
        "thumbnail": str(thumbnail).strip()[:128] if thumbnail is not None else None,
    }
    target.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"ok": True, "path": str(target), "waypoint": rec}


def waypoint_list(copilot_root: str | Path) -> dict[str, Any]:
    """List saved waypoint JSON bookmarks under `<copilot_root>/waypoints/`."""
    wroot = Path(copilot_root) / "waypoints"
    items: list[dict[str, Any]] = []
    if wroot.is_dir():
        for wf in sorted(wroot.glob("*.json")):
            try:
                items.append(json.loads(wf.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
    return {"ok": True, "count": len(items), "waypoints": items}


def write_live_ctrl(data_dir: str | Path, settings: dict[str, Any]) -> dict[str, Any]:
    """Write allowlisted key=value toggles to `<data_dir>/live_ctrl.ini`."""
    if not isinstance(settings, dict) or not settings:
        raise ValueError("settings must be a non-empty dict")
    clean_items: dict[str, str] = {}
    for k, v in settings.items():
        key = str(k).strip().lower()
        if key not in LIVE_CTRL_ALLOWLIST:
            raise ValueError(f"disallowed live_ctrl key: {k!r}")
        if isinstance(v, bool):
            val = "on" if v else "off"
        else:
            val = str(v).strip()
        if not val or not _LIVE_VAL_RE.match(val):
            raise ValueError(f"invalid live_ctrl value for {key}: {v!r}")
        clean_items[key] = val
    ddir = Path(data_dir)
    ddir.mkdir(parents=True, exist_ok=True)
    ini_path = ddir / "live_ctrl.ini"
    ini_path.write_text(
        "\n".join(f"{k} = {v}" for k, v in sorted(clean_items.items())) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {"ok": True, "path": str(ini_path), "settings": clean_items}


def trigger_passes_now(capture_dir: str | Path) -> dict[str, Any]:
    """Write `passes_now` trigger file(s), auto-detecting `<scene>/captures/` when present."""
    cdir = Path(capture_dir).resolve()
    cdir.mkdir(parents=True, exist_ok=True)
    ts = _utc_now()
    cap_sub = (cdir / "captures").resolve()
    auto_detected = cdir.name.lower() != "captures" and cap_sub.is_dir()
    raw_targets: list[Path] = [cap_sub, cdir] if auto_detected else [cdir]
    targets: list[Path] = []
    seen: set[str] = set()
    for tdir in raw_targets:
        key = os.path.normcase(str(tdir.resolve()))
        if key not in seen:
            seen.add(key)
            targets.append(tdir)
    written: list[str] = []
    for tdir in targets:
        trig = tdir / "passes_now"
        trig.write_text(ts + "\n", encoding="utf-8", newline="\n")
        written.append(str(trig))
    return {
        "ok": True,
        "path": written[0],
        "paths": written,
        "auto_detected_captures": auto_detected,
        "timestamp_utc": ts,
    }


BENCH_CTRL_MAPPING = "Local\\LarpBenchCtrlV1"
BENCH_CTRL_MAGIC = 0x4C424331
BENCH_CTRL_SIZE = 4096
_BENCH_V2_FMT = "<IIIIIIQIIQ4f4f4f4f4fQQIIII4ffI"
_BENCH_V2_SIZE = struct.calcsize(_BENCH_V2_FMT)  # 0xB8 (184 bytes)
_FLAG_OFFSETS_VERIFIED = 1 << 6
_FLAG_CAMERA_SETTLED = 1 << 7
_FLAG_STREAMING_IDLE = 1 << 8
_TIME_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")
_WEATHER_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_SEQ_LINE_RE = re.compile(r"^\s*seq\s*=\s*(\d+)\s*$", re.IGNORECASE)


def _safe_float(val: Any, digits: int = 4) -> float | None:
    f = float(val)
    return round(f, digits) if math.isfinite(f) else None


def parse_bench_ctrl_v2(raw: bytes) -> dict[str, Any]:
    """Unpack a `BenchCtrlV2` (`0xB8` byte) snapshot into a clean JSON-ready dict."""
    if len(raw) < _BENCH_V2_SIZE:
        return {"attached": False, "error": "buffer too short"}
    vals = struct.unpack_from(_BENCH_V2_FMT, raw, 0)
    magic, version, heartbeat, status_flags, ini_seq, applied_seq = vals[0:6]
    if magic != BENCH_CTRL_MAGIC:
        return {"attached": False, "error": f"invalid magic: 0x{magic:08x}"}
    main_base, game_tick_count, engine_time_ms, frame_index = vals[6:10]
    cam_right = [_safe_float(x, 5) for x in vals[10:14]]
    cam_up = [_safe_float(x, 5) for x in vals[14:18]]
    cam_back = [_safe_float(x, 5) for x in vals[18:22]]
    cam_pos = [_safe_float(x, 4) for x in vals[22:26]]
    cam_persp = [_safe_float(x, 4) for x in vals[26:30]]
    stream_used, stream_budget, stream_starved, _pad = vals[30:34]
    pose_seq, poll_interval_ms = vals[34:36]
    player_pos = [_safe_float(x, 4) for x in vals[36:40]]
    time_of_day_sec = _safe_float(vals[40], 2)
    dominant_cam_kind = int(vals[41])

    fx, fy, fz = -float(vals[18]), -float(vals[19]), -float(vals[20])
    if all(math.isfinite(c) for c in (fx, fy, fz)):
        yaw_deg = _safe_float(math.degrees(math.atan2(fy, fx)), 3) if (fx != 0.0 or fy != 0.0) else 0.0
        pitch_deg = _safe_float(math.degrees(math.atan2(fz, math.hypot(fx, fy))), 3) if (fx != 0.0 or fy != 0.0 or fz != 0.0) else 0.0
    else:
        yaw_deg = None
        pitch_deg = None

    return {
        "attached": True,
        "magic": magic,
        "version": int(version),
        "heartbeat": int(heartbeat),
        "status_flags": int(status_flags),
        "offsets_verified": bool(status_flags & _FLAG_OFFSETS_VERIFIED),
        "camera_settled": bool(status_flags & _FLAG_CAMERA_SETTLED),
        "streaming_idle": bool(status_flags & _FLAG_STREAMING_IDLE),
        "ini_seq": int(ini_seq),
        "applied_seq": int(applied_seq),
        "main_base": int(main_base),
        "game_tick_count": int(game_tick_count),
        "engine_time_ms": int(engine_time_ms),
        "frame_index": int(frame_index),
        "cam_right": cam_right,
        "cam_up": cam_up,
        "cam_back": cam_back,
        "cam_pos": cam_pos,
        "cam_persp": cam_persp,
        "yaw_deg": yaw_deg,
        "pitch_deg": pitch_deg,
        "stream_used_bytes": int(stream_used),
        "stream_budget_bytes": int(stream_budget),
        "stream_starved": int(stream_starved),
        "pose_seq": int(pose_seq),
        "poll_interval_ms": int(poll_interval_ms),
        "player_pos": player_pos,
        "time_of_day_sec": time_of_day_sec,
        "dominant_cam_kind": dominant_cam_kind,
        "orbit_detected": dominant_cam_kind == 2,
    }


def read_bench_pose(
    *,
    mapping_name: str = BENCH_CTRL_MAPPING,
    max_retries: int = 10,
    read_bytes_fn: Callable[[], bytes | None] | None = None,
) -> dict[str, Any]:
    """Read-only seqlock snapshot of `Local\\LarpBenchCtrlV1` (`BenchCtrlV2`, `4096` B)."""
    if read_bytes_fn is not None:
        for _ in range(max(1, int(max_retries))):
            snap = read_bytes_fn()
            if snap is None or len(snap) < _BENCH_V2_SIZE:
                return {"attached": False}
            seq1 = struct.unpack_from("<I", snap, 0x98)[0]
            if seq1 & 1:
                continue
            snap2 = read_bytes_fn()
            if snap2 is None or len(snap2) < _BENCH_V2_SIZE:
                return {"attached": False}
            seq2 = struct.unpack_from("<I", snap2, 0x98)[0]
            if seq1 == seq2:
                return parse_bench_ctrl_v2(snap)
        return {"attached": False, "error": "seqlock contention"}

    if os.name != "nt":
        return {"attached": False}

    FILE_MAP_READ = 0x0004
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenFileMappingW.restype = wintypes.HANDLE
    kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel32.MapViewOfFile.restype = ctypes.c_void_p
    kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    kernel32.UnmapViewOfFile.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenFileMappingW(FILE_MAP_READ, False, mapping_name)
    if not handle:
        return {"attached": False}
    view = kernel32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, BENCH_CTRL_SIZE)
    if not view:
        kernel32.CloseHandle(handle)
        return {"attached": False}
    try:
        for _ in range(max(1, int(max_retries))):
            seq1 = struct.unpack_from("<I", ctypes.string_at(view + 0x98, 4), 0)[0]
            if seq1 & 1:
                continue
            raw = ctypes.string_at(view, _BENCH_V2_SIZE)
            seq2 = struct.unpack_from("<I", ctypes.string_at(view + 0x98, 4), 0)[0]
            if seq1 == seq2:
                return parse_bench_ctrl_v2(raw)
        return {"attached": False, "error": "seqlock contention"}
    finally:
        kernel32.UnmapViewOfFile(view)
        kernel32.CloseHandle(handle)


def write_bench_mod_ini(
    data_dir: str | Path,
    *,
    teleport: list[float] | tuple[float, float, float, float] | None = None,
    time_of_day: str | None = None,
    freeze_time: bool | None = None,
    weather: str | None = None,
) -> dict[str, Any]:
    """Atomically write validated Tier-2 directives to `<data_dir>/bench_mod.ini` with monotonic `seq`."""
    lines_kv: dict[str, str] = {}
    if teleport is not None:
        if not isinstance(teleport, (list, tuple)) or len(teleport) != 4:
            raise ValueError("teleport must be [x, y, z, yaw]")
        nums = [float(v) for v in teleport]
        if not all(math.isfinite(v) for v in nums):
            raise ValueError("teleport coordinates must be finite")
        x, y, z, yaw = nums
        if not (-20000.0 <= x <= 20000.0 and -20000.0 <= y <= 20000.0 and -20000.0 <= z <= 20000.0):
            raise ValueError("teleport x/y/z out of bounds [-20000, 20000]")
        lines_kv["teleport"] = f"{x:.4f},{y:.4f},{z:.4f},{yaw:.3f}"

    if time_of_day is not None:
        tod = str(time_of_day).strip()
        m = _TIME_HHMM_RE.match(tod)
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            raise ValueError(f"invalid time_of_day (expected HH:MM 00:00..23:59): {time_of_day!r}")
        lines_kv["time_of_day"] = tod

    if freeze_time is not None:
        if not isinstance(freeze_time, bool):
            raise ValueError("freeze_time must be a boolean")
        lines_kv["freeze_time"] = "on" if freeze_time else "off"

    if weather is not None:
        w = str(weather).strip()
        if not _WEATHER_RE.match(w):
            raise ValueError(f"invalid weather token: {weather!r}")
        lines_kv["weather"] = w

    if not lines_kv:
        raise ValueError("at least one bench_mod.ini directive is required")

    ddir = Path(data_dir)
    ddir.mkdir(parents=True, exist_ok=True)
    ini_path = ddir / "bench_mod.ini"
    prev_seq = 0
    if ini_path.is_file():
        try:
            for ln in ini_path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = _SEQ_LINE_RE.match(ln)
                if m:
                    prev_seq = max(prev_seq, int(m.group(1)))
        except OSError:
            pass
    next_seq = prev_seq + 1
    out_lines = [f"seq = {next_seq}"] + [f"{k} = {v}" for k, v in sorted(lines_kv.items())]
    tmp_path = ddir / f".bench_mod.ini.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, ini_path)
    return {"ok": True, "path": str(ini_path), "seq": next_seq, "directives": lines_kv}


def save_waypoint(name: str, copilot_root: str | Path, **kwargs: Any) -> dict[str, Any]:
    """Alias for `waypoint_save`."""
    return waypoint_save(name, copilot_root, **kwargs)


def list_waypoints(copilot_root: str | Path) -> dict[str, Any]:
    """Alias for `waypoint_list`."""
    return waypoint_list(copilot_root)


def delete_waypoint(name: str, copilot_root: str | Path) -> dict[str, Any]:
    """Delete a validated waypoint JSON under `<copilot_root>/waypoints/<name>.json`."""
    clean = name.strip()
    if not clean or not _SCENE_RE.match(clean):
        raise ValueError(f"invalid waypoint name: {name!r}")
    wroot = (Path(copilot_root).resolve() / "waypoints").resolve()
    target = (wroot / f"{clean}.json").resolve()
    if not target.is_relative_to(wroot) or target.parent != wroot:
        raise ValueError(f"waypoint path escapes waypoints root: {target}")
    existed = target.is_file()
    if existed:
        target.unlink()
    return {"ok": True, "name": clean, "deleted": existed}


def warp_to_waypoint(
    name: str,
    copilot_root: str | Path,
    data_dir: str | Path,
    *,
    time_of_day: str | None = None,
    freeze_time: bool | None = None,
    weather: str | None = None,
) -> dict[str, Any]:
    """Load a saved waypoint JSON and write a validated `bench_mod.ini` teleport directive."""
    clean = name.strip()
    if not clean or not _SCENE_RE.match(clean):
        raise ValueError(f"invalid waypoint name: {name!r}")
    wroot = (Path(copilot_root).resolve() / "waypoints").resolve()
    target = (wroot / f"{clean}.json").resolve()
    if not target.is_relative_to(wroot) or target.parent != wroot or not target.is_file():
        raise FileNotFoundError(f"waypoint not found: {clean!r}")
    wp = json.loads(target.read_text(encoding="utf-8"))
    pos = wp.get("cam_pos") or [0.0, 0.0, 0.0]
    yaw = float(wp.get("yaw_deg") or 0.0)
    tod = time_of_day if time_of_day is not None else wp.get("time_of_day")
    ini_res = write_bench_mod_ini(
        data_dir,
        teleport=[float(pos[0]), float(pos[1]), float(pos[2]), yaw],
        time_of_day=tod,
        freeze_time=freeze_time,
        weather=weather,
    )
    return {"ok": True, "waypoint": clean, "bench_mod": ini_res}


DEFAULT_4_SCENES: tuple[dict[str, str], ...] = (
    {"name": "sunlit-noon", "time_of_day": "12:00", "weather": "clear"},
    {"name": "golden-dusk", "time_of_day": "18:30", "weather": "overcast"},
    {"name": "night-clear", "time_of_day": "22:30", "weather": "clear"},
    {"name": "storm-rain", "time_of_day": "15:00", "weather": "rain"},
)


def _vec3_finite(vec: Any) -> tuple[float, float, float] | None:
    if not isinstance(vec, (list, tuple)) or len(vec) < 3:
        return None
    try:
        vals = (float(vec[0]), float(vec[1]), float(vec[2]))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    return vals


def _vec3_unit_dot(a: Any, b: Any) -> float | None:
    va = _vec3_finite(a)
    vb = _vec3_finite(b)
    if va is None or vb is None:
        return None
    na = math.sqrt(va[0] * va[0] + va[1] * va[1] + va[2] * va[2])
    nb = math.sqrt(vb[0] * vb[0] + vb[1] * vb[1] + vb[2] * vb[2])
    if na <= 1e-12 or nb <= 1e-12:
        return None
    dot = (va[0] * vb[0] + va[1] * vb[1] + va[2] * vb[2]) / (na * nb)
    return _safe_float(max(-1.0, min(1.0, dot)), 6)


def compute_pose_delta(ref_pose: dict[str, Any], cur_pose: dict[str, Any]) -> dict[str, Any]:
    """Compute finite-guarded orientation/position drift and idle-orbit detection between two poses."""
    dot_back = _vec3_unit_dot(ref_pose.get("cam_back"), cur_pose.get("cam_back"))
    dot_up = _vec3_unit_dot(ref_pose.get("cam_up"), cur_pose.get("cam_up"))
    p_ref = _vec3_finite(ref_pose.get("cam_pos")) or _vec3_finite(ref_pose.get("player_pos"))
    p_cur = _vec3_finite(cur_pose.get("cam_pos")) or _vec3_finite(cur_pose.get("player_pos"))
    pos_err_m: float | None = None
    if p_ref is not None and p_cur is not None:
        dx, dy, dz = p_cur[0] - p_ref[0], p_cur[1] - p_ref[1], p_cur[2] - p_ref[2]
        pos_err_m = _safe_float(math.sqrt(dx * dx + dy * dy + dz * dz), 4)
    orbit_detected = cur_pose.get("dominant_cam_kind") == 2
    pose_matched = (
        not orbit_detected
        and dot_back is not None
        and dot_back >= 0.9995
        and (pos_err_m is None or pos_err_m <= 1.5)
    )
    return {
        "dot_back": dot_back,
        "dot_up": dot_up,
        "pos_err_m": pos_err_m,
        "orbit_detected": orbit_detected,
        "pose_matched": pose_matched,
    }


def generate_anti_orbit_script(
    out_path: str | Path,
    *,
    press_a_times: tuple[float, ...] | list[float] = (25, 35, 45, 55, 65),
    keepalive_start_s: float = 75.0,
    keepalive_end_s: float = 480.0,
    interval_s: float = 6.0,
) -> Path:
    """Write a UTF-8 `LARP_INPUT_SCRIPT` with boot `press A` steps and zero-net right-stick anti-orbit pulses."""
    if interval_s <= 0 or keepalive_end_s < keepalive_start_s:
        raise ValueError("invalid keepalive interval/range")
    lines: list[str] = []
    for t in press_a_times:
        lines.append(f"{float(t):.2f}s press A 250")
    t = float(keepalive_start_s)
    end = float(keepalive_end_s)
    step = float(interval_s)
    while t <= end + 1e-9:
        lines.append(f"{t:.2f}s stick r 0.02 0.0")
        lines.append(f"{t + 0.04:.2f}s stick r -0.02 0.0")
        lines.append(f"{t + 0.08:.2f}s stick r 0 0")
        t += step
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return dst


def run_tier2_4scene_batch(
    scene_prefix: str,
    data_dir: str | Path,
    copilot_dir: str | Path,
    *,
    scenes: tuple[dict[str, str], ...] | list[dict[str, str]] = DEFAULT_4_SCENES,
    settle_s: float = 15.0,
    capture_s: float = 15.0,
    idle_orbit_guard: bool = True,
    keep_awake: bool = True,
    log_path: str | Path | None = None,
    commit_sha: str | None = None,
    commit_range: str | None = None,
    interleaved_control: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    read_pose_fn: Callable[[], dict[str, Any]] = read_bench_pose,
    find_proc_fn: Callable[[int | None], dict[str, Any] | None] = find_running_larp,
    presentmon_exe_fn: Callable[[], Path | None] = _find_presentmon_exe,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    sleep_fn: Callable[[float], None] = time.sleep,
    set_exec_state_fn: Callable[[int], int] | None = None,
) -> dict[str, Any]:
    """Run a deterministic Tier-2 multi-scene batch with settle tracking, PresentMon, and 2 Hz idle-orbit guard."""
    clean_prefix = scene_prefix.strip()
    if not clean_prefix or not _SCENE_RE.match(clean_prefix):
        raise ValueError(f"invalid scene_prefix: {scene_prefix!r}")
    settle_f = float(settle_s)
    capture_f = float(capture_s)
    if not (math.isfinite(settle_f) and 1.0 <= settle_f <= 120.0):
        raise ValueError(f"settle_s out of bounds [1..120]: {settle_s}")
    if not (math.isfinite(capture_f) and 3.0 <= capture_f <= 120.0):
        raise ValueError(f"capture_s out of bounds [3..120]: {capture_s}")

    croot = Path(copilot_dir).resolve()
    out_dir = (croot / clean_prefix).resolve()
    if not out_dir.is_relative_to(croot) or out_dir == croot:
        raise ValueError(f"batch output escapes copilot_dir: {out_dir}")

    init_pose = read_pose_fn()
    if not init_pose.get("attached") or not init_pose.get("offsets_verified"):
        return {
            "ok": False,
            "scene_prefix": clean_prefix,
            "error": "BenchCtrlV2 detached or offsets_verified is false",
            "pose": init_pose,
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    target = find_proc_fn(None)
    pm_exe = presentmon_exe_fn()
    scene_results: list[dict[str, Any]] = []

    def _emit(payload: dict[str, Any]) -> None:
        if progress_cb is not None:
            progress_cb(payload)

    def _run_batch_loop() -> None:
        for idx, sc in enumerate(scenes):
            sname = str(sc.get("name") or "").strip()
            if not sname or not _SCENE_RE.match(sname):
                raise ValueError(f"invalid scene name in batch: {sname!r}")
            _emit({"scene_index": idx, "scene_count": len(scenes), "scene_name": sname, "phase": "applying", "pose_matched": None, "orbit_detected": False})
            teleport = sc.get("teleport")
            ini_res = write_bench_mod_ini(
                data_dir,
                teleport=teleport,
                time_of_day=sc.get("time_of_day"),
                freeze_time=True,
                weather=sc.get("weather"),
            )
            target_seq = int(ini_res["seq"])

            applied = False
            waited = 0.0
            while waited <= 10.0 + 1e-9:
                cur_p = read_pose_fn()
                if int(cur_p.get("applied_seq") or 0) >= target_seq:
                    applied = True
                    break
                sleep_fn(0.25)
                waited += 0.25

            _emit({"scene_index": idx, "scene_count": len(scenes), "scene_name": sname, "phase": "settling", "pose_matched": None, "orbit_detected": False})
            slept = 0.0
            stream_starved_max = 0
            while slept < settle_f - 1e-9:
                dt = min(1.0, settle_f - slept)
                sleep_fn(dt)
                slept += dt
                sp = read_pose_fn()
                stream_starved_max = max(stream_starved_max, int(sp.get("stream_starved") or 0))

            ref_pose = read_pose_fn()
            pm_csv = out_dir / f"{sname}_presentmon.csv"
            pm_proc = None
            pm_status = "skipped_not_found"
            if target is not None and pm_exe is not None:
                pm_cmd = [
                    str(pm_exe),
                    "--process_id", str(target["pid"]),
                    "--timed", str(int(math.ceil(capture_f))),
                    "--output_file", str(pm_csv),
                    "--terminate_after_timed",
                    "--no_console_stats",
                ]
                try:
                    pm_proc = popen_fn(pm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_SUBPROC_WIN_KWARGS)
                    pm_status = "started"
                except OSError as exc:
                    pm_status = f"start_failed:{exc}"

            _emit({"scene_index": idx, "scene_count": len(scenes), "scene_name": sname, "phase": "capturing", "pose_matched": True, "orbit_detected": False})
            min_dot_back: float | None = None
            max_pos_err_m: float | None = None
            any_orbit = bool(ref_pose.get("dominant_cam_kind") == 2)
            all_matched = not any_orbit
            if idle_orbit_guard:
                cap_slept = 0.0
                while cap_slept < capture_f - 1e-9:
                    dt = min(0.5, capture_f - cap_slept)
                    sleep_fn(dt)
                    cap_slept += dt
                    delta = compute_pose_delta(ref_pose, read_pose_fn())
                    if delta["dot_back"] is not None:
                        min_dot_back = delta["dot_back"] if min_dot_back is None else min(min_dot_back, delta["dot_back"])
                    if delta["pos_err_m"] is not None:
                        max_pos_err_m = delta["pos_err_m"] if max_pos_err_m is None else max(max_pos_err_m, delta["pos_err_m"])
                    if delta["orbit_detected"]:
                        any_orbit = True
                    if not delta["pose_matched"]:
                        all_matched = False
                    _emit({
                        "scene_index": idx,
                        "scene_count": len(scenes),
                        "scene_name": sname,
                        "phase": "capturing",
                        "pose_matched": all_matched,
                        "orbit_detected": any_orbit,
                    })
            else:
                sleep_fn(capture_f)

            if pm_proc is not None:
                try:
                    rc = pm_proc.wait(timeout=max(10.0, capture_f + 10.0))
                    pm_status = f"exited:{rc}"
                except Exception:
                    pm_proc.terminate()
                    pm_status = "terminated_timeout"

            pm_stats: dict[str, Any] = {"present": False, "frames": 0}
            if pm_csv.is_file():
                rows = presentmon.load_presentmon_csv(pm_csv)
                pm_stats = {"present": True, **presentmon.summarize_rows(rows)}

            scene_results.append({
                "scene": sname,
                "time_of_day": sc.get("time_of_day"),
                "weather": sc.get("weather"),
                "ini_seq": target_seq,
                "applied": applied,
                "settle_s": settle_f,
                "capture_s": capture_f,
                "stream_settled": stream_starved_max == 0,
                "min_dot_back": min_dot_back,
                "max_pos_err_m": max_pos_err_m,
                "orbit_detected": any_orbit,
                "pose_matched": all_matched,
                "presentmon_status": pm_status,
                "presentmon_csv": pm_csv.name if pm_csv.is_file() else None,
                "presentmon": pm_stats,
            })

    with _display_wake_lock(keep_awake, set_exec_state_fn):
        _run_batch_loop()

    play_log_info = log_metrics.parse_play_log(Path(log_path) if log_path else out_dir)
    if play_log_info.get("present"):
        prep_3d = (play_log_info.get("frame_3d") or {}).get("prep_3d_med_ms")
        for sres in scene_results:
            pm = sres.get("presentmon") or {}
            cpu_b = pm.get("cpu_busy_med_ms")
            if cpu_b is not None and prep_3d is not None:
                pm["non_prep_cpu_ms"] = round(float(cpu_b) - float(prep_3d), 2)

    summary = {
        "ok": True,
        "schema": 1,
        "scene_prefix": clean_prefix,
        "timestamp_utc": _utc_now(),
        "settle_s": settle_f,
        "capture_s": capture_f,
        "idle_orbit_guard": bool(idle_orbit_guard),
        "wake_lock": bool(keep_awake),
        "provenance": {
            "commit_sha": commit_sha,
            "commit_range": commit_range,
            "interleaved_control": interleaved_control,
        },
        "scene_count": len(scene_results),
        "all_pose_matched": all(s["pose_matched"] for s in scene_results),
        "any_orbit_detected": any(s["orbit_detected"] for s in scene_results),
        "play_log": play_log_info,
        "scenes": scene_results,
    }
    sum_path = out_dir / "batch_4scene_summary.json"
    tmp_path = out_dir / f".batch_4scene_summary.json.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, sum_path)
    _emit({"scene_index": len(scenes), "scene_count": len(scenes), "scene_name": "", "phase": "done", "pose_matched": summary["all_pose_matched"], "orbit_detected": summary["any_orbit_detected"]})
    return summary


def run_interleaved_4scene_pair(
    control_prefix: str,
    candidate_prefix: str,
    data_dir: str | Path,
    copilot_dir: str | Path,
    *,
    commit_range: str | None = None,
    **batch_kwargs: Any,
) -> dict[str, Any]:
    """Run back-to-back paired control vs candidate 4-scene batches to eliminate multi-hour baseline drift."""
    ctrl = run_tier2_4scene_batch(
        control_prefix,
        data_dir,
        copilot_dir,
        interleaved_control=None,
        **batch_kwargs,
    )
    if not ctrl.get("ok"):
        return {"ok": False, "interleaved": True, "control": ctrl, "candidate": None, "compare": None}
    cand = run_tier2_4scene_batch(
        candidate_prefix,
        data_dir,
        copilot_dir,
        commit_range=commit_range,
        interleaved_control=control_prefix,
        **batch_kwargs,
    )
    croot = Path(copilot_dir).resolve()
    comp = presentmon.compare_runs(croot / control_prefix, croot / candidate_prefix) if cand.get("ok") else None
    return {
        "ok": bool(ctrl.get("ok") and cand.get("ok")),
        "interleaved": True,
        "control": ctrl,
        "candidate": cand,
        "compare": comp,
    }


def capture_shimmer_burst(
    scene: str,
    *,
    frames: int = 14,
    interval_ms: float = 40.0,
    out_dir: str | Path,
    pid: int | None = None,
    threshold_delta: float = 6.0,
    mask_rects: list[tuple[float, float, float, float]] | None = None,
    find_proc_fn: Callable[[int | None], dict[str, Any] | None] = find_running_larp,
    capture_png_fn: Callable[..., dict[str, Any]] = capture_window_png,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Capture 12-16 consecutive static-pose PNGs, score Artifact (D) shimmer, and write red-hot heatmap PNG."""
    clean_scene = scene.strip()
    if not clean_scene or not _SCENE_RE.match(clean_scene):
        raise ValueError(f"invalid scene name: {scene!r}")
    count = int(frames)
    if count < 2 or count > 32:
        raise ValueError(f"frames out of bounds [2..32]: {frames}")
    dt = max(0.0, float(interval_ms)) / 1000.0

    target = find_proc_fn(pid)
    if target is None:
        return {"ok": False, "scene": clean_scene, "error": f"no running larp.exe window found (pid={pid})"}

    out = Path(out_dir)
    shimmer_dir = out / "shimmer"
    shimmer_dir.mkdir(parents=True, exist_ok=True)
    captured_paths: list[Path] = []
    for idx in range(1, count + 1):
        png_path = shimmer_dir / f"shimmer-{idx:03d}.png"
        capture_png_fn(png_path, hwnd=int(target["hwnd"]))
        if png_path.is_file():
            captured_paths.append(png_path)
        if idx < count and dt > 0.0:
            sleep_fn(dt)

    if len(captured_paths) < 2:
        return {"ok": False, "scene": clean_scene, "frames_captured": len(captured_paths), "error": "insufficient burst frames"}

    heatmap_path = out / "shimmer_heatmap.png"
    shimmer_res = visual_gate.score_shimmer_burst(
        captured_paths,
        out_heatmap_png=heatmap_path,
        threshold_delta=threshold_delta,
        mask_rects=mask_rects,
    )
    summary = {
        "ok": True,
        "scene": clean_scene,
        "timestamp_utc": _utc_now(),
        "frames_requested": count,
        "frames_captured": len(captured_paths),
        "shimmer_files": [p.name for p in captured_paths],
        "heatmap_path": str(heatmap_path),
        "artifact_d_shimmer": shimmer_res,
    }
    (out / "shimmer_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    return summary


def _seconds_to_hhmm(tod_sec: float | None) -> str | None:
    if tod_sec is None or not math.isfinite(float(tod_sec)):
        return None
    total_min = int(round(float(tod_sec) / 60.0)) % (24 * 60)
    return f"{total_min // 60:02d}:{total_min % 60:02d}"


def save_live_waypoint(
    name: str,
    copilot_root: str | Path,
    *,
    time_of_day: str | None = None,
    weather: str | None = None,
    fixture: str | None = None,
    notes: str | None = None,
    pose_override: dict[str, Any] | None = None,
    read_pose_fn: Callable[[], dict[str, Any]] = read_bench_pose,
    snap_png_bytes: bytes | None = None,
) -> dict[str, Any]:
    """1-click live waypoint capture: reads live pose (`BenchCtrlV2` or override) + optional thumbnail PNG."""
    pose = pose_override if pose_override is not None else read_pose_fn()
    cam_pos = pose.get("cam_pos") or pose.get("player_pos") or [0.0, 0.0, 0.0]
    pos3 = [float(cam_pos[0]), float(cam_pos[1]), float(cam_pos[2])] if len(cam_pos) >= 3 else [0.0, 0.0, 0.0]
    yaw = float(pose.get("yaw_deg") or 0.0)
    pitch = float(pose.get("pitch_deg") or 0.0)
    tod = time_of_day if time_of_day is not None else _seconds_to_hhmm(pose.get("time_of_day_sec"))

    thumb_name: str | None = None
    if snap_png_bytes:
        clean = name.strip()
        if not clean or not _SCENE_RE.match(clean):
            raise ValueError(f"invalid waypoint name: {name!r}")
        wroot = (Path(copilot_root).resolve() / "waypoints").resolve()
        wroot.mkdir(parents=True, exist_ok=True)
        thumb_path = (wroot / f"{clean}.png").resolve()
        if thumb_path.is_relative_to(wroot) and thumb_path.parent == wroot:
            thumb_path.write_bytes(snap_png_bytes)
            thumb_name = thumb_path.name

    res = waypoint_save(
        name,
        copilot_root,
        cam_pos=pos3,
        yaw_deg=yaw,
        pitch_deg=pitch,
        time_of_day=tod,
        weather=weather or pose.get("weather"),
        fixture=fixture,
        notes=notes,
        thumbnail=thumb_name,
    )
    res["pose_attached"] = bool(pose.get("attached"))
    return res


def run_tier1_aba_gate(
    base_run: str | Path,
    head_run: str | Path,
    *,
    base2_ref: str | Path | None = None,
    aba_interleave: bool = False,
    shimmer_dir: str | Path | None = None,
    capture_shimmer: bool = False,
    shimmer_frames: int = 14,
    out_dir: str | Path | None = None,
    **ab_kwargs: Any,
) -> dict[str, Any]:
    """Tier-1 locked micro-A-B-A regression gate (+ 1 static-pose shimmer burst check)."""
    from larp_qa import bisect  # noqa: PLC0415

    ab_res = bisect.run_ab_compare(
        base_run,
        head_run,
        base2_ref=base2_ref,
        aba_interleave=aba_interleave,
        out_dir=out_dir,
        **ab_kwargs,
    )
    shimmer_res: dict[str, Any] | None = None
    if shimmer_dir is not None:
        burst = visual_gate.find_shimmer_burst(shimmer_dir)
        if len(burst) >= 2:
            shimmer_res = visual_gate.score_shimmer_burst(
                burst,
                out_heatmap_png=Path(shimmer_dir) / "shimmer_heatmap.png",
            )
    elif capture_shimmer:
        shimmer_out = Path(out_dir) if out_dir else Path(head_run)
        shimmer_res = capture_shimmer_burst("tier1-shimmer", frames=shimmer_frames, out_dir=shimmer_out)
    else:
        head_burst = visual_gate.find_shimmer_burst(head_run)
        if len(head_burst) >= 2:
            shimmer_res = visual_gate.score_shimmer_burst(
                head_burst,
                out_heatmap_png=Path(head_run) / "shimmer_heatmap.png",
            )
    return {
        "ok": bool(ab_res.get("ok")),
        "tier": 1,
        "mode": "micro_aba",
        "ab_compare": ab_res,
        "verdict": ab_res.get("verdict"),
        "shimmer_gate": shimmer_res,
    }


def run_tier2_waypoint_suite(
    suite_name: str,
    waypoints: list[str],
    data_dir: str | Path,
    copilot_dir: str | Path,
    *,
    settle_s: float = 24.0,
    capture_s: float = 15.0,
    shimmer_frames: int = 14,
    platform_mode: str = "auto",
    idle_orbit_guard: bool = True,
    keep_awake: bool = True,
    runner_hook_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    read_pose_fn: Callable[[], dict[str, Any]] = read_bench_pose,
    find_proc_fn: Callable[[int | None], dict[str, Any] | None] = find_running_larp,
    capture_png_fn: Callable[..., dict[str, Any]] = capture_window_png,
    presentmon_exe_fn: Callable[[], Path | None] = _find_presentmon_exe,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    sleep_fn: Callable[[float], None] = time.sleep,
    set_exec_state_fn: Callable[[int], int] | None = None,
) -> dict[str, Any]:
    """Tier-2 Multi-Waypoint Visual & Streaming Torture Suite (4-6 saved waypoints + 20-30s stream_settled wait)."""
    clean_suite = suite_name.strip()
    if not clean_suite or not _SCENE_RE.match(clean_suite):
        raise ValueError(f"invalid suite_name: {suite_name!r}")
    if not waypoints or not (1 <= len(waypoints) <= 8):
        raise ValueError("waypoints must contain 1 to 8 saved waypoint names (4-6 recommended)")
    settle_f = float(settle_s)
    capture_f = float(capture_s)
    if not (math.isfinite(settle_f) and 1.0 <= settle_f <= 120.0):
        raise ValueError(f"settle_s out of bounds [1..120]: {settle_s}")
    if not (math.isfinite(capture_f) and 1.0 <= capture_f <= 120.0):
        raise ValueError(f"capture_s out of bounds [1..120]: {capture_s}")

    croot = Path(copilot_dir).resolve()
    out_dir = (croot / clean_suite).resolve()
    if not out_dir.is_relative_to(croot) or out_dir == croot:
        raise ValueError(f"suite output escapes copilot_dir: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    plat = platform_mode.strip().lower()
    if plat == "auto":
        plat = "windows" if os.name == "nt" else "linux"

    target = find_proc_fn(None) if plat == "windows" else None
    pm_exe = presentmon_exe_fn() if plat == "windows" else None
    wp_results: list[dict[str, Any]] = []

    def _run_suite() -> None:
        for wp_name in waypoints:
            wp_dir = out_dir / wp_name
            wp_dir.mkdir(parents=True, exist_ok=True)
            warp_res = warp_to_waypoint(wp_name, croot, data_dir, freeze_time=True)
            target_seq = int((warp_res.get("bench_mod") or {}).get("seq") or 0)

            # Wait up to 10s for directive ack when BenchCtrlV2 attached, then settle 20-30s for streaming
            applied = False
            waited = 0.0
            while waited <= 10.0 + 1e-9:
                cur_p = read_pose_fn()
                if not cur_p.get("attached"):
                    applied = True
                    break
                if int(cur_p.get("applied_seq") or 0) >= target_seq:
                    applied = True
                    break
                sleep_fn(0.25)
                waited += 0.25

            slept = 0.0
            stream_settled = True
            stream_starved_max = 0
            while slept < settle_f - 1e-9:
                dt = min(1.0, settle_f - slept)
                sleep_fn(dt)
                slept += dt
                sp = read_pose_fn()
                if sp.get("attached"):
                    starved = int(sp.get("stream_starved") or 0)
                    stream_starved_max = max(stream_starved_max, starved)
                    if slept >= settle_f - 1e-9:
                        stream_settled = bool(sp.get("streaming_idle", starved == 0)) and (stream_starved_max == 0)

            hook_meta: dict[str, Any] = {}
            if runner_hook_fn is not None:
                hook_meta = runner_hook_fn({"waypoint": wp_name, "out_dir": wp_dir, "platform": plat, "capture_s": capture_f})

            pm_csv = wp_dir / f"{wp_name}_presentmon.csv"
            pm_proc = None
            pm_status = "linux_mangohud" if plat == "linux" else "skipped_not_found"
            if plat == "windows" and target is not None and pm_exe is not None:
                pm_cmd = [
                    str(pm_exe),
                    "--process_id", str(target["pid"]),
                    "--timed", str(int(math.ceil(capture_f))),
                    "--output_file", str(pm_csv),
                    "--terminate_after_timed",
                    "--no_console_stats",
                ]
                try:
                    pm_proc = popen_fn(pm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_SUBPROC_WIN_KWARGS)
                    pm_status = "started"
                except OSError as exc:
                    pm_status = f"start_failed:{exc}"

            ref_pose = read_pose_fn()
            any_orbit = bool(ref_pose.get("attached") and ref_pose.get("dominant_cam_kind") == 2)
            all_matched = not any_orbit
            if idle_orbit_guard and ref_pose.get("attached"):
                cap_slept = 0.0
                while cap_slept < capture_f - 1e-9:
                    dt = min(0.5, capture_f - cap_slept)
                    sleep_fn(dt)
                    cap_slept += dt
                    delta = compute_pose_delta(ref_pose, read_pose_fn())
                    if delta["orbit_detected"]:
                        any_orbit = True
                    if not delta["pose_matched"]:
                        all_matched = False
            elif runner_hook_fn is None:
                sleep_fn(capture_f)

            if pm_proc is not None:
                try:
                    rc = pm_proc.wait(timeout=max(10.0, capture_f + 10.0))
                    pm_status = f"exited:{rc}"
                except Exception:
                    pm_proc.terminate()
                    pm_status = "terminated_timeout"

            shimmer_res: dict[str, Any] | None = None
            if shimmer_frames >= 2:
                if plat == "windows" and target is not None:
                    sh_out = capture_shimmer_burst(
                        wp_name,
                        frames=shimmer_frames,
                        out_dir=wp_dir,
                        find_proc_fn=find_proc_fn,
                        capture_png_fn=capture_png_fn,
                        sleep_fn=sleep_fn,
                    )
                    shimmer_res = sh_out.get("artifact_d_shimmer")
                else:
                    existing_burst = visual_gate.find_shimmer_burst(wp_dir)
                    if len(existing_burst) >= 2:
                        shimmer_res = visual_gate.score_shimmer_burst(
                            existing_burst,
                            out_heatmap_png=wp_dir / "shimmer_heatmap.png",
                        )

            try:
                presentmon.find_presentmon_csv(wp_dir)
                frame_stats = presentmon.summarize_run(wp_dir)
            except FileNotFoundError:
                frame_stats = {"present": False, "frames": 0}
            vis_res = visual_gate.score_run_artifacts(wp_dir)

            wp_results.append({
                "waypoint": wp_name,
                "applied": applied,
                "settle_s": settle_f,
                "capture_s": capture_f,
                "stream_settled": stream_settled,
                "stream_starved_max": stream_starved_max,
                "pose_matched": all_matched,
                "orbit_detected": any_orbit,
                "presentmon_status": pm_status,
                "frame_stats": frame_stats,
                "visual_gate": vis_res,
                "shimmer_gate": shimmer_res,
                "hook_meta": hook_meta,
            })

    with _display_wake_lock(keep_awake and plat == "windows", set_exec_state_fn):
        _run_suite()

    summary = {
        "ok": True,
        "tier": 2,
        "schema": 1,
        "suite_name": clean_suite,
        "platform": plat,
        "timestamp_utc": _utc_now(),
        "settle_s": settle_f,
        "capture_s": capture_f,
        "waypoint_count": len(wp_results),
        "all_stream_settled": all(w["stream_settled"] for w in wp_results),
        "all_pose_matched": all(w["pose_matched"] for w in wp_results),
        "any_orbit_detected": any(w["orbit_detected"] for w in wp_results),
        "waypoints": wp_results,
    }
    sum_path = out_dir / "tier2_waypoint_suite_summary.json"
    tmp_path = out_dir / f".tier2_suite.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, sum_path)
    return summary
