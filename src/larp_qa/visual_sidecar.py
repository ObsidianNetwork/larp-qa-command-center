"""Cross-platform clean-room Visual QA Sidecar & Visual Annotation Inbox for `larp-qa`.

Zero-D3D12-hook capture across Windows (Win32 PrintWindow/BitBlt) and Linux (Wayland `grim` /
X11 `maim`/`import`/`scrot`/`ffmpeg` + `SIGUSR1` trigger), supporting:
- `live`: global hotkey (`Ctrl+Shift+F9`) snaps raw frame, opens translucent annotation overlay
  (boxes, arrows, freehand, tags, note), attaches `play.log` / build SHA / frame / FPS / VRAM /
  `visual-gate` provenance, and queues to the localhost dashboard Visual Bug Inbox.
- `aba`: silent A-B-A capture mode without stealing focus or polluting PresentMon frame times.
"""
from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from larp_qa import copilot, scrub, visual_gate

DEFAULT_HOTKEY_LIVE = "Ctrl+Shift+F9"
DEFAULT_HOTKEY_ABA = "F9"
DEFAULT_WAYPOINT_HOTKEY = "Ctrl+Shift+F8"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
VALID_STATUSES = frozenset({"open", "triaged", "resolved", "archived"})
ALLOWED_TOOLS = frozenset({"rect", "arrow", "freehand"})

_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+\.(png|jpg|jpeg|webp)$")
_ITEM_ID_RE = re.compile(r"^vis_[a-zA-Z0-9_-]{6,48}$")


class VisualSidecarError(RuntimeError):
    """Domain error with an HTTP-compatible status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)


def _utc_iso_ms() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(target: Path, payload: Any) -> None:
    _atomic_write_bytes(target, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))


def encode_rgba_to_png(width: int, height: int, rgba_bytes: bytes) -> bytes:
    """Pure-stdlib RGBA -> PNG encoder."""
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        raise ValueError("PNG dimensions must be positive")
    if len(rgba_bytes) != w * h * 4:
        raise ValueError("RGBA buffer length mismatch")
    stride = w * 4
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows.extend(rgba_bytes[y * stride : (y + 1) * stride])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def detect_magic_mime(buf: bytes) -> str | None:
    if len(buf) < 12:
        return None
    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if buf[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_png_dimensions(buf: bytes) -> tuple[int, int]:
    if len(buf) >= 24 and buf[:8] == b"\x89PNG\r\n\x1a\n" and buf[12:16] == b"IHDR":
        w, h = struct.unpack(">II", buf[16:24])
        return int(w), int(h)
    return 0, 0


def resolve_capture_mode(
    requested_mode: str = "auto",
    *,
    aba_phase: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    req = str(requested_mode or "auto").strip().lower()
    if req in ("live", "aba"):
        return req
    env = environ if environ is not None else os.environ
    for key in ("LARP_ABA_MODE", "LARP_BENCH_MODE", "BENCH_ABA_MODE"):
        val = str(env.get(key) or "").strip().lower()
        if val in ("1", "true", "yes", "on", "aba", "bench"):
            return "aba"
        if val in ("live", "interactive"):
            return "live"
    if aba_phase and str(aba_phase).strip():
        return "aba"
    return "live"


def parse_hotkey_spec(spec: str) -> tuple[int, int, str]:
    parts = [p.strip() for p in str(spec or DEFAULT_HOTKEY_LIVE).split("+") if p.strip()]
    if not parts:
        parts = ["Ctrl", "Shift", "F9"]
    mods = 0
    names: list[str] = []
    key_tok = parts[-1].upper()
    for tok in parts[:-1]:
        t = tok.upper()
        if t in ("CTRL", "CONTROL"):
            mods |= 0x0002
            if "Ctrl" not in names:
                names.append("Ctrl")
        elif t == "SHIFT":
            mods |= 0x0004
            if "Shift" not in names:
                names.append("Shift")
        elif t in ("ALT", "MENU"):
            mods |= 0x0001
            if "Alt" not in names:
                names.append("Alt")
        elif t in ("WIN", "SUPER", "META"):
            mods |= 0x0008
            if "Super" not in names:
                names.append("Super")
        else:
            raise VisualSidecarError(400, f"Unsupported hotkey modifier: {tok!r}")
    if re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", key_tok):
        vk = 0x70 + int(key_tok[1:]) - 1
    elif len(key_tok) == 1 and key_tok.isalnum():
        vk = ord(key_tok)
    else:
        raise VisualSidecarError(400, f"Unsupported hotkey key: {key_tok!r}")
    return mods, vk, "+".join([*names, key_tok])


@dataclass
class RawFrame:
    width: int
    height: int
    capture_ms: float
    backend: str
    rgba_bytes: bytes | None = None
    png_bytes: bytes | None = None
    window_title: str = ""

    def to_png_bytes(self) -> bytes:
        if self.png_bytes is not None:
            return self.png_bytes
        if self.rgba_bytes is None:
            raise VisualSidecarError(500, "Empty RawFrame")
        self.png_bytes = encode_rgba_to_png(self.width, self.height, self.rgba_bytes)
        return self.png_bytes


def _find_window_win32(pid: int | None, title_substr: str | None) -> tuple[int | None, str]:
    if os.name != "nt":
        return None, ""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    matches: list[tuple[int, str]] = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    needle = (title_substr or "").strip().lower()

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if pid is not None:
            wpid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if int(wpid.value) != int(pid):
                return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        if needle and needle not in title.lower():
            return True
        if pid is None and not needle:
            return True
        matches.append((int(hwnd), title))
        return False

    if pid is not None or needle:
        user32.EnumWindows(EnumProc(_cb), 0)
        if matches:
            return matches[0]
        return None, ""

    fg = int(user32.GetForegroundWindow() or 0)
    return (fg, "") if fg else (None, "")


def _capture_windows_gdi(*, pid: int | None = None, window_title: str | None = None) -> RawFrame:
    if os.name != "nt":
        raise VisualSidecarError(400, "Windows capture requires Windows")
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hwnd, found_title = _find_window_win32(pid, window_title)

    t0 = time.perf_counter()
    if hwnd:
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            hwnd = None
        else:
            w = max(1, int(rect.right - rect.left))
            h = max(1, int(rect.bottom - rect.top))
            hdc_src = user32.GetWindowDC(wintypes.HWND(hwnd))
            dc_hwnd = wintypes.HWND(hwnd)
    if not hwnd:
        x = int(user32.GetSystemMetrics(76))
        y = int(user32.GetSystemMetrics(77))
        w = max(1, int(user32.GetSystemMetrics(78)) or int(user32.GetSystemMetrics(0)))
        h = max(1, int(user32.GetSystemMetrics(79)) or int(user32.GetSystemMetrics(1)))
        hdc_src = user32.GetDC(None)
        dc_hwnd = None
    else:
        x = y = 0

    hdc_mem = gdi32.CreateCompatibleDC(hdc_src)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_src, w, h)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)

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

    try:
        if hwnd:
            ok = bool(user32.PrintWindow(wintypes.HWND(hwnd), hdc_mem, 0x00000002))
            if not ok:
                gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_src, 0, 0, 0x00CC0020 | 0x40000000)
            backend = "win32_printwindow"
        else:
            gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_src, x, y, 0x00CC0020 | 0x40000000)
            backend = "win32_bitblt_desktop"
        bmi = _BMIH(biSize=ctypes.sizeof(_BMIH), biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        bgra = bytearray(buf.raw)
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(dc_hwnd, hdc_src)

    bgra[0::4], bgra[2::4] = bgra[2::4], bgra[0::4]
    if len(bgra) >= 4:
        bgra[3::4] = b"\xff" * (len(bgra) // 4)
    return RawFrame(width=w, height=h, capture_ms=elapsed_ms, backend=backend, rgba_bytes=bytes(bgra), window_title=found_title)


def detect_linux_display_session(environ: Mapping[str, str] | None = None) -> str:
    env = environ if environ is not None else os.environ
    if (env.get("WAYLAND_DISPLAY") or "").strip() or (env.get("XDG_SESSION_TYPE") or "").strip().lower() == "wayland":
        return "wayland"
    if (env.get("DISPLAY") or "").strip():
        return "x11"
    return "headless"


def _capture_linux(
    *,
    environ: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., Any] = subprocess.run,
) -> RawFrame:
    session = detect_linux_display_session(environ)
    t0 = time.perf_counter()
    with tempfile.NamedTemporaryFile(prefix="larp_vis_", suffix=".png", delete=False) as tf:
        tmp_png = Path(tf.name)
    try:
        cmd: list[str] | None = None
        backend = ""
        if session == "wayland" and which_fn("grim"):
            cmd = ["grim", str(tmp_png)]
            backend = "wayland_grim"
        elif which_fn("maim"):
            cmd = ["maim", str(tmp_png)]
            backend = "x11_maim"
        elif which_fn("import"):
            cmd = ["import", "-window", "root", str(tmp_png)]
            backend = "x11_import"
        elif which_fn("scrot"):
            cmd = ["scrot", str(tmp_png)]
            backend = "x11_scrot"
        elif which_fn("ffmpeg") and ((environ or os.environ).get("DISPLAY")):
            disp = (environ or os.environ).get("DISPLAY", ":0")
            cmd = ["ffmpeg", "-y", "-f", "x11grab", "-i", disp, "-vframes", "1", str(tmp_png)]
            backend = "x11_ffmpeg"
        elif which_fn("grim"):
            cmd = ["grim", str(tmp_png)]
            backend = "wayland_grim"
        if cmd is None:
            raise VisualSidecarError(501, f"No screenshot tool available for Linux session={session!r}")
        proc = run_fn(cmd, capture_output=True, text=True, timeout=5.0, check=False)
        if proc.returncode != 0 or not tmp_png.is_file() or tmp_png.stat().st_size == 0:
            raise VisualSidecarError(500, f"{backend} capture failed")
        png = tmp_png.read_bytes()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        w, h = parse_png_dimensions(png)
        return RawFrame(width=max(1, w), height=max(1, h), capture_ms=elapsed_ms, backend=backend, png_bytes=png)
    finally:
        try:
            tmp_png.unlink(missing_ok=True)
        except OSError:
            pass


def capture_frame(
    *,
    pid: int | None = None,
    window_title: str | None = None,
    platform_name: str | None = None,
    capture_fn: Callable[[], RawFrame] | None = None,
) -> RawFrame:
    if capture_fn is not None:
        return capture_fn()
    plat = (platform_name or os.name).lower()
    if plat == "nt" or plat.startswith("win"):
        return _capture_windows_gdi(pid=pid, window_title=window_title)
    return _capture_linux()


def _sanitize_text(text: str) -> str:
    """Redact clean-room scrub violations from user/log text without leaking paths or tokens."""
    if not text:
        return ""
    cleaned = re.sub(r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|lin_api_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._-]{20,})", "[REDACTED]", text)
    if scrub.scrub_text(cleaned):
        # Mask home paths cleanly if present in play.log tail
        cleaned = re.sub(r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9_.-]+", "<USER_PROFILE>", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9_.-]+/", "/home/user/", cleaned, flags=re.IGNORECASE)
    return cleaned


def collect_provenance(
    *,
    build_tag: str | None = None,
    commit_sha: str | None = None,
    scene: str | None = None,
    frame: int | None = None,
    fps: float | None = None,
    vram_mb: float | None = None,
    aba_phase: str | None = None,
    log_path: str | Path | None = None,
    telemetry_path: str | Path | None = None,
    run_dir: str | Path | None = None,
) -> dict[str, Any]:
    rdir = Path(run_dir) if run_dir else None
    if log_path is None and rdir is not None and (rdir / "play.log").is_file():
        log_path = rdir / "play.log"
    if telemetry_path is None and rdir is not None and (rdir / "telemetry.jsonl").is_file():
        telemetry_path = rdir / "telemetry.jsonl"

    seal_meta: dict[str, Any] = {}
    if rdir is not None:
        for cand in (rdir / "larp-seal.json", rdir.parent / "larp-seal.json"):
            if cand.is_file():
                try:
                    seal_meta = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
                    break
                except (OSError, ValueError):
                    pass

    tel_meta: dict[str, Any] = {}
    if telemetry_path and Path(telemetry_path).is_file():
        try:
            for ln in reversed(Path(telemetry_path).read_text(encoding="utf-8", errors="replace").splitlines()[-50:]):
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                if isinstance(rec, dict):
                    tel_meta = rec
                    break
        except (OSError, ValueError):
            pass

    log_tail = ""
    if log_path and Path(log_path).is_file():
        try:
            lines = [ln.rstrip() for ln in Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()[-30:] if ln.strip()]
            log_tail = _sanitize_text("\n".join(lines[-25:]))[-2500:]
        except OSError:
            pass

    def _opt_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
            return round(f, 2) if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    raw_frame = frame if frame is not None else tel_meta.get("frame")
    resolved_frame = int(raw_frame) if isinstance(raw_frame, (int, float)) and not isinstance(raw_frame, bool) else None

    return {
        "build_tag": _sanitize_text(str(build_tag or tel_meta.get("build_tag") or seal_meta.get("tag") or "")).strip()[:120],
        "commit_sha": _sanitize_text(str(commit_sha or tel_meta.get("commit_sha") or seal_meta.get("commit_sha") or "")).strip()[:64],
        "scene": _sanitize_text(str(scene or tel_meta.get("scene") or (rdir.name if rdir else ""))).strip()[:120],
        "frame": resolved_frame,
        "fps": _opt_float(fps if fps is not None else tel_meta.get("fps")),
        "vram_mb": _opt_float(vram_mb if vram_mb is not None else tel_meta.get("vram_mb")),
        "aba_phase": str(aba_phase).strip()[:16] if aba_phase else None,
        "play_log_tail": log_tail,
        "platform": os.name,
    }


def normalize_markup_data(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"version": 1, "items": []}
    out_items: list[dict[str, Any]] = []
    for entry in (raw.get("items") or [])[:200]:
        if not isinstance(entry, Mapping):
            continue
        tool = str(entry.get("tool") or entry.get("type") or "").strip().lower()
        if tool not in ALLOWED_TOOLS:
            continue
        color = str(entry.get("color") or "#f43f5e").strip()[:32]
        rec: dict[str, Any] = {"tool": tool, "color": color}
        if tool in ("rect", "arrow"):
            for k in ("x1", "y1", "x2", "y2"):
                try:
                    rec[k] = round(float(entry.get(k, 0.0)), 4)
                except (TypeError, ValueError):
                    rec[k] = 0.0
        else:
            pts = []
            for pt in (entry.get("points") or [])[:500]:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    try:
                        pts.append([round(float(pt[0]), 4), round(float(pt[1]), 4)])
                    except (TypeError, ValueError):
                        continue
            rec["points"] = pts
        out_items.append(rec)
    return {"version": 1, "items": out_items}


def normalize_tags(raw: Any) -> list[str]:
    parts = [p.strip() for p in raw.split(",")] if isinstance(raw, str) else ([str(p).strip() for p in raw] if isinstance(raw, (list, tuple)) else [])
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        c = _sanitize_text(p)[:40]
        if c and c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out[:20]


def decode_data_url(data_url: str) -> bytes:
    m = re.match(r"^data:([^;]+);base64,(.+)$", str(data_url or "").strip(), re.IGNORECASE | re.DOTALL)
    if not m:
        raise VisualSidecarError(400, "Invalid image dataUrl")
    try:
        buf = base64.b64decode(m.group(2).strip(), validate=True)
    except Exception as exc:
        raise VisualSidecarError(400, f"Invalid base64 image: {exc}") from exc
    if not buf or len(buf) > MAX_IMAGE_BYTES:
        raise VisualSidecarError(413, "Image empty or exceeds 10 MB limit")
    if not detect_magic_mime(buf):
        raise VisualSidecarError(415, "Unsupported image format")
    return buf


class VisualInboxStore:
    """Thread-safe localhost Visual Bug & Annotation Inbox store under `<copilot_dir>/visual_inbox`."""

    def __init__(self, inbox_dir: str | Path) -> None:
        self.root = Path(inbox_dir).resolve()
        self.media_dir = self.root / "media"
        self.index_file = self.root / "inbox.json"
        self._lock = threading.Lock()

    def _load_locked(self) -> list[dict[str, Any]]:
        if not self.index_file.is_file():
            return []
        try:
            data = json.loads(self.index_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return []
        items = data.get("items") if isinstance(data, dict) else data
        return [dict(x) for x in (items or []) if isinstance(x, dict)]

    def _save_locked(self, items: list[dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.index_file, {"version": 1, "updated_at": _utc_iso_ms(), "items": items})

    def _resolve_media(self, filename: str) -> Path:
        clean = str(filename or "").strip()
        if not _FILENAME_RE.match(clean):
            raise VisualSidecarError(400, f"Invalid media filename: {clean!r}")
        root_res = self.media_dir.resolve()
        cand = (root_res / clean).resolve()
        if not cand.is_relative_to(root_res) or cand.parent != root_res:
            raise VisualSidecarError(403, "Media path escapes visual_inbox/media")
        return cand

    def _save_image(self, image_bytes: bytes, prefix: str = "cap") -> tuple[str, int, int, str]:
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            raise VisualSidecarError(413, "Image empty or exceeds 10 MB")
        mime = detect_magic_mime(image_bytes)
        if not mime:
            raise VisualSidecarError(415, "Unsupported image magic bytes")
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[mime]
        w, h = parse_png_dimensions(image_bytes) if mime == "image/png" else (0, 0)
        fname = f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:8]}.{ext}"
        target = self._resolve_media(fname)
        _atomic_write_bytes(target, image_bytes)
        return fname, w, h, mime

    def read_media(self, filename: str) -> tuple[bytes, str]:
        target = self._resolve_media(filename)
        if not target.is_file():
            raise VisualSidecarError(404, f"Media not found: {filename}")
        data = target.read_bytes()
        return data, (detect_magic_mime(data) or "application/octet-stream")

    def create_item(
        self,
        *,
        image_bytes: bytes | None = None,
        data_url: str | None = None,
        annotated_data_url: str | None = None,
        shimmer_heatmap_bytes: bytes | None = None,
        shimmer_heatmap_data_url: str | None = None,
        artifact_d_shimmer: Mapping[str, Any] | None = None,
        mode: str = "live",
        title: str = "",
        note: str = "",
        tags: Any = None,
        markup_data: Any = None,
        provenance: Mapping[str, Any] | None = None,
        capture_backend: str = "",
        capture_ms: float | None = None,
        hotkey: str = "",
        silent: bool | None = None,
        score_visual_gate: bool = True,
    ) -> dict[str, Any]:
        if image_bytes is None and data_url:
            image_bytes = decode_data_url(data_url)
        if image_bytes is None:
            raise VisualSidecarError(400, "image_bytes or dataUrl required")

        mode_norm = "aba" if str(mode or "").strip().lower() == "aba" else "live"
        raw_file, w, h, mime = self._save_image(image_bytes, prefix=f"{mode_norm}_raw")
        ann_file: str | None = None
        if annotated_data_url:
            ann_file, _, _, _ = self._save_image(decode_data_url(annotated_data_url), prefix=f"{mode_norm}_ann")
        shim_file: str | None = None
        if shimmer_heatmap_bytes is None and shimmer_heatmap_data_url:
            shimmer_heatmap_bytes = decode_data_url(shimmer_heatmap_data_url)
        if shimmer_heatmap_bytes is not None:
            shim_file, _, _, _ = self._save_image(shimmer_heatmap_bytes, prefix=f"{mode_norm}_shimmer")

        gate_score: dict[str, Any] | None = None
        if score_visual_gate and mime == "image/png":
            try:
                gate_score = visual_gate.score_frame(self._resolve_media(raw_file))
            except Exception:
                gate_score = None

        prov = dict(provenance or {})
        clean_title = _sanitize_text(str(title or "")).strip()[:180]
        if not clean_title:
            scene = prov.get("scene") or "capture"
            phase = f" [{prov['aba_phase']}]" if prov.get("aba_phase") else ""
            clean_title = f"{mode_norm.upper()}: {scene}{phase}"

        item_id = f"vis_{uuid.uuid4().hex[:12]}"
        item = {
            "id": item_id,
            "created_at": _utc_iso_ms(),
            "updated_at": _utc_iso_ms(),
            "status": "open",
            "mode": mode_norm,
            "silent": bool(mode_norm == "aba" if silent is None else silent),
            "focus_stolen": False,
            "title": clean_title,
            "note": _sanitize_text(str(note or "")).strip()[:2000],
            "tags": normalize_tags(tags),
            "markup_data": normalize_markup_data(markup_data),
            "width": w,
            "height": h,
            "mime_type": mime,
            "raw_filename": raw_file,
            "raw_url": f"/api/visual-inbox/image?file={raw_file}",
            "annotated_filename": ann_file,
            "annotated_url": f"/api/visual-inbox/image?file={ann_file}" if ann_file else None,
            "shimmer_heatmap_filename": shim_file,
            "shimmer_heatmap_url": f"/api/visual-inbox/image?file={shim_file}" if shim_file else None,
            "artifact_d_shimmer": dict(artifact_d_shimmer) if isinstance(artifact_d_shimmer, Mapping) else None,
            "capture_backend": str(capture_backend or ""),
            "capture_ms": round(float(capture_ms), 3) if capture_ms is not None else None,
            "hotkey": str(hotkey or ""),
            "provenance": prov,
            "visual_gate": gate_score,
        }
        with self._lock:
            items = self._load_locked()
            items.insert(0, item)
            self._save_locked(items[:500])
        return item

    def list_items(self, *, status: str | None = None, mode: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = self._load_locked()
        st = str(status or "").strip().lower()
        md = str(mode or "").strip().lower()
        out = []
        for it in items:
            if st and st != "all" and str(it.get("status") or "").lower() != st:
                continue
            if md and md != "all" and str(it.get("mode") or "").lower() != md:
                continue
            out.append(it)
            if len(out) >= max(1, min(500, int(limit))):
                break
        return out

    def update_item(
        self,
        item_id: str,
        *,
        status: str | None = None,
        note: str | None = None,
        tags: Any = None,
        markup_data: Any = None,
        annotated_data_url: str | None = None,
    ) -> dict[str, Any]:
        clean = str(item_id or "").strip()
        if not _ITEM_ID_RE.match(clean):
            raise VisualSidecarError(400, f"Invalid item id: {clean!r}")
        ann_file: str | None = None
        if annotated_data_url:
            ann_file, _, _, _ = self._save_image(decode_data_url(annotated_data_url), prefix="live_ann")
        with self._lock:
            items = self._load_locked()
            idx = next((i for i, x in enumerate(items) if x.get("id") == clean), None)
            if idx is None:
                raise VisualSidecarError(404, f"Visual inbox item not found: {clean}")
            it = dict(items[idx])
            if status is not None:
                st_norm = str(status).strip().lower()
                if st_norm not in VALID_STATUSES:
                    raise VisualSidecarError(400, f"Invalid status: {status!r}")
                it["status"] = st_norm
            if note is not None:
                it["note"] = _sanitize_text(str(note)).strip()[:2000]
            if tags is not None:
                it["tags"] = normalize_tags(tags)
            if markup_data is not None:
                it["markup_data"] = normalize_markup_data(markup_data)
            if ann_file:
                it["annotated_filename"] = ann_file
                it["annotated_url"] = f"/api/visual-inbox/image?file={ann_file}"
            it["updated_at"] = _utc_iso_ms()
            items[idx] = it
            self._save_locked(items)
            return it


class VisualSidecarRunner:
    """Clean-room per-run sidecar runner for `larp-qa`."""

    def __init__(
        self,
        *,
        mode: str = "auto",
        hotkey: str | None = None,
        waypoint_hotkey: str | None = None,
        pid: int | None = None,
        window_title: str | None = None,
        build_tag: str | None = None,
        commit_sha: str | None = None,
        scene: str | None = None,
        frame: int | None = None,
        fps: float | None = None,
        vram_mb: float | None = None,
        aba_phase: str | None = None,
        log_path: str | Path | None = None,
        telemetry_path: str | Path | None = None,
        run_dir: str | Path | None = None,
        inbox_dir: str | Path = Path("qa-data/copilot/visual_inbox"),
        copilot_root: str | Path | None = None,
        dashboard_url: str | None = None,
        webhook_url: str | None = None,
        default_tags: Sequence[str] | None = None,
        no_overlay: bool = False,
        shimmer_frames: int = 0,
        shimmer_interval_ms: float = 40.0,
        capture_fn: Callable[[], RawFrame] | None = None,
        overlay_fn: Callable[[RawFrame, Mapping[str, Any]], dict[str, Any] | None] | None = None,
        read_pose_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.requested_mode = str(mode or "auto").strip().lower()
        self.resolved_mode = resolve_capture_mode(self.requested_mode, aba_phase=aba_phase)
        self.hotkey = hotkey or (DEFAULT_HOTKEY_ABA if self.resolved_mode == "aba" else DEFAULT_HOTKEY_LIVE)
        self.waypoint_hotkey = waypoint_hotkey or DEFAULT_WAYPOINT_HOTKEY
        self.pid = pid
        self.window_title = window_title
        self.build_tag = build_tag
        self.commit_sha = commit_sha
        self.scene = scene
        self.frame = frame
        self.fps = fps
        self.vram_mb = vram_mb
        self.aba_phase = aba_phase
        self.log_path = log_path
        self.telemetry_path = telemetry_path
        self.run_dir = run_dir
        self.store = VisualInboxStore(inbox_dir)
        self.copilot_root = Path(copilot_root).resolve() if copilot_root is not None else self.store.root.parent
        self.dashboard_url = (dashboard_url or "").strip() or None
        self.webhook_url = (webhook_url or "").strip() or None
        self.default_tags = list(default_tags or [])
        self.no_overlay = bool(no_overlay)
        self.shimmer_frames = int(shimmer_frames)
        self.shimmer_interval_ms = float(shimmer_interval_ms)
        self._capture_fn = capture_fn
        self._overlay_fn = overlay_fn
        self._read_pose_fn = read_pose_fn or copilot.read_bench_pose
        self._work_q: queue.Queue[tuple[RawFrame, str, dict[str, Any] | None] | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._processed: list[dict[str, Any]] = []

    def start_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()

    def _worker_loop(self) -> None:
        while True:
            task = self._work_q.get()
            if task is None:
                self._work_q.task_done()
                break
            rf, mode_now, ov = task
            try:
                self._processed.append(self._finalize(rf, mode_now, ov))
            except Exception as exc:
                self._processed.append({"ok": False, "error": str(exc)})
            finally:
                self._work_q.task_done()

    def _finalize(
        self,
        rf: RawFrame,
        mode_now: str,
        ov: dict[str, Any] | None,
        *,
        shimmer_heatmap_bytes: bytes | None = None,
        artifact_d_shimmer: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        png = rf.to_png_bytes()
        prov = collect_provenance(
            build_tag=self.build_tag,
            commit_sha=self.commit_sha,
            scene=self.scene,
            frame=self.frame,
            fps=self.fps,
            vram_mb=self.vram_mb,
            aba_phase=self.aba_phase,
            log_path=self.log_path,
            telemetry_path=self.telemetry_path,
            run_dir=self.run_dir,
        )
        tags = (ov or {}).get("tags", self.default_tags)
        note = (ov or {}).get("note", "")
        markup_data = (ov or {}).get("markup_data")
        if self.dashboard_url:
            url = self.dashboard_url.rstrip("/") + "/api/visual-inbox"
            payload: dict[str, Any] = {
                "dataUrl": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
                "mode": mode_now,
                "silent": mode_now == "aba",
                "note": note,
                "tags": tags,
                "markup_data": markup_data,
                "provenance": prov,
                "capture_backend": rf.backend,
                "capture_ms": rf.capture_ms,
                "hotkey": self.hotkey,
            }
            if shimmer_heatmap_bytes:
                payload["shimmerHeatmapDataUrl"] = "data:image/png;base64," + base64.b64encode(shimmer_heatmap_bytes).decode("ascii")
            if artifact_d_shimmer is not None:
                payload["artifact_d_shimmer"] = artifact_d_shimmer
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        item = self.store.create_item(
            image_bytes=png,
            shimmer_heatmap_bytes=shimmer_heatmap_bytes,
            artifact_d_shimmer=artifact_d_shimmer,
            mode=mode_now,
            note=note,
            tags=tags,
            markup_data=markup_data,
            provenance=prov,
            capture_backend=rf.backend,
            capture_ms=rf.capture_ms,
            hotkey=self.hotkey,
            silent=(mode_now == "aba"),
        )
        if self.webhook_url and mode_now == "live":
            try:
                req = urllib.request.Request(
                    self.webhook_url,
                    data=json.dumps({"event": "visual_qa_capture", "item": item}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.0):
                    pass
            except Exception:
                pass
        return {"ok": True, "item": item}

    def trigger_capture(self, *, synchronous: bool = False) -> dict[str, Any]:
        mode_now = resolve_capture_mode(self.requested_mode, aba_phase=self.aba_phase)
        rf = capture_frame(pid=self.pid, window_title=self.window_title, capture_fn=self._capture_fn)
        ov: dict[str, Any] | None = None
        if mode_now == "live" and not self.no_overlay and self._overlay_fn is not None:
            ov = self._overlay_fn(rf, {"scene": self.scene, "build_tag": self.build_tag})
            if ov is None:
                return {"ok": True, "cancelled": True, "mode": mode_now, "capture_ms": rf.capture_ms}
        if synchronous:
            res = self._finalize(rf, mode_now, ov)
            res["mode"] = mode_now
            res["capture_ms"] = rf.capture_ms
            return res
        self.start_worker()
        self._work_q.put((rf, mode_now, ov))
        return {"ok": True, "queued_async": True, "mode": mode_now, "capture_ms": rf.capture_ms}

    def capture_shimmer_burst(
        self,
        *,
        frames: int = 14,
        interval_ms: float = 40.0,
        mask_rects: list[tuple[float, float, float, float]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any]:
        """Capture 12-16 consecutive static-pose frames, score Artifact (D) shimmer, and store heatmap + item."""
        count = max(2, min(32, int(frames)))
        dt = max(0.0, float(interval_ms)) / 1000.0
        mode_now = resolve_capture_mode(self.requested_mode, aba_phase=self.aba_phase)
        captured: list[RawFrame] = []
        with tempfile.TemporaryDirectory(prefix="larp_shimmer_") as tmp:
            tdir = Path(tmp)
            paths: list[Path] = []
            for idx in range(1, count + 1):
                rf = capture_frame(pid=self.pid, window_title=self.window_title, capture_fn=self._capture_fn)
                captured.append(rf)
                fp = tdir / f"shimmer-{idx:03d}.png"
                fp.write_bytes(rf.to_png_bytes())
                paths.append(fp)
                if idx < count and dt > 0.0:
                    sleep_fn(dt)
            heatmap_png = tdir / "shimmer_heatmap.png"
            shimmer_res = visual_gate.score_shimmer_burst(paths, out_heatmap_png=heatmap_png, mask_rects=mask_rects)
            heatmap_bytes = heatmap_png.read_bytes() if heatmap_png.is_file() else None
            shimmer_res["heatmap_path"] = None

        res = self._finalize(
            captured[0],
            mode_now,
            {"tags": sorted(set([*self.default_tags, "shimmer-burst"])), "note": f"Artifact D shimmer_index={shimmer_res['shimmer_index']}"},
            shimmer_heatmap_bytes=heatmap_bytes,
            artifact_d_shimmer=shimmer_res,
        )
        res["mode"] = mode_now
        res["capture_ms"] = captured[0].capture_ms
        res["artifact_d_shimmer"] = shimmer_res
        return res

    def save_waypoint_action(
        self,
        name: str | None = None,
        *,
        time_of_day: str | None = None,
        weather: str | None = None,
        notes: str | None = None,
        pose_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """1-click Save Waypoint action: captures live pose + thumbnail PNG into `waypoints/<name>.json`."""
        wp_name = (name or f"{self.scene or 'wp'}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}").strip()
        rf = capture_frame(pid=self.pid, window_title=self.window_title, capture_fn=self._capture_fn)
        return copilot.save_live_waypoint(
            wp_name,
            self.copilot_root,
            time_of_day=time_of_day,
            weather=weather,
            notes=notes,
            pose_override=pose_override,
            read_pose_fn=self._read_pose_fn,
            snap_png_bytes=rf.to_png_bytes(),
        )

    def flush(self) -> list[dict[str, Any]]:
        self._work_q.join()
        self._stop_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._work_q.put(None)
            self._worker_thread.join(timeout=5.0)
        return list(self._processed)

    def run_hotkey_loop(self, *, max_captures: int | None = None) -> list[dict[str, Any]]:
        self.start_worker()
        count = 0
        if os.name == "nt":
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            mods, vk, _ = parse_hotkey_spec(self.hotkey)
            if not user32.RegisterHotKey(None, 1, mods | 0x4000, vk):
                raise VisualSidecarError(500, f"RegisterHotKey failed for {self.hotkey!r}")
            wp_registered = False
            try:
                wmods, wvk, _ = parse_hotkey_spec(self.waypoint_hotkey)
                wp_registered = bool(user32.RegisterHotKey(None, 2, wmods | 0x4000, wvk))
            except Exception:
                wp_registered = False
            msg = wintypes.MSG()
            try:
                while not self._stop_event.is_set():
                    if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        if msg.message == 0x0312 and int(msg.wParam) == 1:
                            self.trigger_capture(synchronous=False)
                            count += 1
                            if max_captures is not None and count >= max_captures:
                                break
                        elif msg.message == 0x0312 and int(msg.wParam) == 2:
                            self.save_waypoint_action()
                    else:
                        time.sleep(0.02)
            except KeyboardInterrupt:
                pass
            finally:
                user32.UnregisterHotKey(None, 1)
                if wp_registered:
                    user32.UnregisterHotKey(None, 2)
        else:
            ev_cap = threading.Event()
            ev_wp = threading.Event()
            prev1 = signal.getsignal(signal.SIGUSR1)
            signal.signal(signal.SIGUSR1, lambda _s, _f: ev_cap.set())
            has_usr2 = hasattr(signal, "SIGUSR2")
            prev2 = signal.getsignal(signal.SIGUSR2) if has_usr2 else None
            if has_usr2:
                signal.signal(signal.SIGUSR2, lambda _s, _f: ev_wp.set())
            try:
                while not self._stop_event.is_set():
                    if ev_cap.wait(timeout=0.1):
                        ev_cap.clear()
                        self.trigger_capture(synchronous=False)
                        count += 1
                        if max_captures is not None and count >= max_captures:
                            break
                    if ev_wp.is_set():
                        ev_wp.clear()
                        self.save_waypoint_action()
            except KeyboardInterrupt:
                pass
            finally:
                signal.signal(signal.SIGUSR1, prev1)
                if has_usr2 and prev2 is not None:
                    signal.signal(signal.SIGUSR2, prev2)
        return self.flush()
