"""Title-agnostic Co-Pilot Capture and Save-Slot Fixture Snapshots for `larp-qa-command-center`.

- `copilot_capture`: attaches to a running `larp.exe` PID without stealing input or killing it,
  captures PresentMon CSV + evenly-spaced window PNGs (`PrintWindow`), tails optional log/telemetry,
  runs `visual_gate` + PresentMon stats, and writes `copilot_summary.json`.
- `fixture_snapshot`: read-only copies save/profile files from `--data-dir` into `<fixtures_root>/<name>/`
  with a SHA-256 `manifest.json` (never mutates `--data-dir`).
- `fixture_list`: lists saved fixtures and verifies every manifest SHA-256 digest.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics as st
import subprocess
import time
from typing import Any, Callable

from larp_qa import presentmon, visual_gate

_SCENE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_PW_RENDERFULLCONTENT = 0x00000002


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
    """Locate a visible running `larp.exe` window/PID on Windows without stealing focus."""
    if os.name != "nt":
        return None
    ps_cmd = [
        "pwsh", "-NoProfile", "-Command",
        f"Get-Process -Name '{Path(exe_name).stem}' -ErrorAction SilentlyContinue | "
        "Where-Object { [int64]$_.MainWindowHandle -ne 0 } | "
        "Select-Object Id, @{Name='MainWindowHandle';Expression={[int64]$_.MainWindowHandle}}, MainWindowTitle | ConvertTo-Json -Compress",
    ]
    proc = subprocess.run(ps_cmd, capture_output=True, text=True, check=False, creationflags=_CREATE_NO_WINDOW)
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
            pm_proc = popen_fn(pm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW)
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
    fixture: str | None = None,
    notes: str | None = None,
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
        "fixture": str(fixture).strip()[:64] if fixture is not None else None,
        "notes": str(notes).strip()[:200] if notes is not None else None,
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
    """Write `<capture_dir>/passes_now` trigger file for the `<100 ms` key-buffer tap."""
    cdir = Path(capture_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    trig = cdir / "passes_now"
    trig.write_text(_utc_now() + "\n", encoding="utf-8", newline="\n")
    return {"ok": True, "path": str(trig), "timestamp_utc": _utc_now()}
