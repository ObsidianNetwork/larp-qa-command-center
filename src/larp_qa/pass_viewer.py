"""Intermediate framebuffer / pass buffer decoder & preview cache for `larp-qa-command-center`.

Supports:
- PNG brightness stretch (`1x` / `5x` / `10x`)
- `PRB1` / raw `R16G16B16A16_FLOAT` or `R32G32B32A32_FLOAT` HDR Reinhard tonemap (`mode="tonemap"`)
- `R8_UNORM` reactive mask false-color heatmap (`mode="heatmap"`)
- `R32_FLOAT` depth linearization (`mode="depth"`)
- `R16G16_FLOAT` motion-vector colorwheel (`mode="mv"`)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import struct
from typing import Any

VALID_MODES = frozenset({"raw", "tonemap", "heatmap", "depth", "mv", "r11g11b10"})
DXGI_FORMAT_R11G11B10_FLOAT = 26
_DIGITS_RE = re.compile(r"(\d+)")


def _natural_key(path: Path) -> tuple[tuple[int, Any], ...]:
    """Type-safe natural sort key splitting decimal runs into ints."""
    return tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in _DIGITS_RE.split(path.as_posix())
        if tok
    )


def _unpack_ufloat(bits: Any, mant_bits: int) -> Any:
    """Vectorized unpack of unsigned 11-bit (5e6m) or 10-bit (5e5m) float (bias 15)."""
    import numpy as np  # noqa: PLC0415

    exp = (bits >> mant_bits) & 0x1F
    mant = bits & ((1 << mant_bits) - 1)
    scale = float(1 << mant_bits)
    out = np.zeros(bits.shape, dtype=np.float32)
    normal = (exp > 0) & (exp < 31)
    sub = (exp == 0) & (mant > 0)
    out[normal] = np.ldexp(1.0 + mant[normal].astype(np.float32) / scale, exp[normal].astype(np.int32) - 15)
    out[sub] = np.ldexp(mant[sub].astype(np.float32) / scale, -14)
    out[exp == 31] = 16.0
    return out


def decode_r11g11b10_float(data: bytes, *, width: int, height: int, row_pitch: int = 0) -> Any:
    """Decode packed `DXGI_FORMAT_R11G11B10_FLOAT` (`u32` per pixel) into `(H, W, 3)` float32 RGB."""
    import numpy as np  # noqa: PLC0415

    stride = row_pitch if row_pitch >= width * 4 else width * 4
    raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 4]
    u32 = np.frombuffer(raw.tobytes(), dtype=np.uint32).reshape((height, width))
    r = _unpack_ufloat(u32 & 0x7FF, 6)
    g = _unpack_ufloat((u32 >> 11) & 0x7FF, 6)
    b = _unpack_ufloat((u32 >> 22) & 0x3FF, 5)
    return np.stack([r, g, b], axis=2)


def parse_prb1_header(data: bytes) -> dict[str, Any] | None:
    """Parse a minimal `PRB1` placed-footprint header if present (`magic`, `w`, `h`, `fmt`, `row_pitch`, `payload_offset`)."""
    if len(data) < 24 or data[:4] != b"PRB1":
        return None
    w, h, fmt, row_pitch, payload_off = struct.unpack_from("<IIIII", data, 4)
    if w == 0 or h == 0 or payload_off > len(data):
        return None
    return {"width": w, "height": h, "dxgi_format": fmt, "row_pitch": row_pitch, "payload_offset": payload_off}


def _decode_raw_array(
    data: bytes,
    *,
    mode: str,
    width: int,
    height: int,
    row_pitch: int = 0,
    stretch: float = 1.0,
    dxgi_format: int | None = None,
) -> Any:
    import numpy as np  # noqa: PLC0415

    if mode in ("raw", "tonemap") and dxgi_format in (27, 28, 29, 87, 90, 91) and len(data) >= height * width * 4:
        stride = row_pitch if (row_pitch >= width * 4 and len(data) >= height * row_pitch) else width * 4
        raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 4]
        rgba = raw.reshape((height, width, 4))
        rgb = rgba[:, :, [2, 1, 0]] if dxgi_format in (87, 90, 91) else rgba[:, :, :3]
        return np.clip(rgb.astype(np.float32) * float(stretch), 0.0, 255.0).astype(np.uint8)

    if mode in ("raw", "tonemap") and dxgi_format == 24 and len(data) >= height * width * 4:
        stride = row_pitch if (row_pitch >= width * 4 and len(data) >= height * row_pitch) else width * 4
        raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 4]
        u32 = np.frombuffer(raw.tobytes(), dtype=np.uint32).reshape((height, width))
        r = (u32 & 0x3FF).astype(np.float32) / 1023.0
        g = ((u32 >> 10) & 0x3FF).astype(np.float32) / 1023.0
        b = ((u32 >> 20) & 0x3FF).astype(np.float32) / 1023.0
        rgb = np.clip(np.stack([r, g, b], axis=2) * float(stretch), 0.0, 1.0)
        return (rgb * 255.0).astype(np.uint8)

    if mode == "r11g11b10" or (mode in ("raw", "tonemap") and dxgi_format == DXGI_FORMAT_R11G11B10_FLOAT):
        if len(data) >= height * width * 4:
            hdr = np.maximum(decode_r11g11b10_float(data, width=width, height=height, row_pitch=row_pitch), 0.0) * float(stretch)
            mapped = hdr / (1.0 + hdr)
            srgb = np.power(np.clip(mapped, 0.0, 1.0), 1.0 / 2.2)
            return (srgb * 255.0).astype(np.uint8)

    if mode == "heatmap" or (mode == "raw" and dxgi_format == 61):
        stride = row_pitch if row_pitch >= width else width
        buf = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, :width]
        v = np.clip(buf.astype(np.float32) * float(stretch) / 255.0, 0.0, 1.0)
        r = np.clip(v * 3.0, 0.0, 1.0)
        g = np.clip(v * 3.0 - 1.0, 0.0, 1.0)
        b = np.clip(v * 3.0 - 2.0, 0.0, 1.0)
        return (np.stack([r, g, b], axis=2) * 255.0).astype(np.uint8)

    if (mode == "depth" or (mode == "raw" and dxgi_format in (21, 39, 40, 41))):
        if dxgi_format == 21 and len(data) >= height * width * 8:
            stride = row_pitch if (row_pitch >= width * 8 and len(data) >= height * row_pitch) else width * 8
            raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 8]
            d = np.frombuffer(raw.tobytes(), dtype=np.float32).reshape((height, width, 2))[:, :, 0]
        elif len(data) >= height * width * 4:
            stride = row_pitch if (row_pitch >= width * 4 and len(data) >= height * row_pitch) else width * 4
            raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 4]
            d = np.frombuffer(raw.tobytes(), dtype=np.float32).reshape((height, width))
        else:
            d = None
        if d is not None:
            d = np.nan_to_num(d, nan=0.0, posinf=1.0, neginf=0.0)
            d_min, d_max = float(d.min()), float(d.max())
            span = max(d_max - d_min, 1e-6)
            norm = np.clip(((d - d_min) / span) * float(stretch), 0.0, 1.0)
            g8 = (norm * 255.0).astype(np.uint8)
            return np.stack([g8, g8, g8], axis=2)

    if (mode == "mv" or (mode == "raw" and dxgi_format == 34)) and len(data) >= height * width * 4:
        stride = row_pitch if row_pitch >= width * 4 else width * 4
        raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 4]
        mv = np.frombuffer(raw.tobytes(), dtype=np.float16).astype(np.float32).reshape((height, width, 2))
        mv = np.nan_to_num(mv, nan=0.0, posinf=0.0, neginf=0.0) * float(stretch)
        mag = np.clip(np.hypot(mv[:, :, 0], mv[:, :, 1]), 0.0, 1.0)
        r = np.clip(0.5 + 0.5 * mv[:, :, 0], 0.0, 1.0)
        g = np.clip(0.5 + 0.5 * mv[:, :, 1], 0.0, 1.0)
        b = np.clip(1.0 - mag, 0.0, 1.0)
        return (np.stack([r, g, b], axis=2) * 255.0).astype(np.uint8)

    # Default / tonemap: R16G16B16A16_FLOAT (8 B/px) or R32G32B32A32_FLOAT (16 B/px), fallback to grayscale uint8
    if len(data) >= height * width * 16 and (row_pitch == 0 or row_pitch >= width * 16):
        stride = row_pitch if row_pitch >= width * 16 else width * 16
        raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 16]
        rgba = np.frombuffer(raw.tobytes(), dtype=np.float32).reshape((height, width, 4))[:, :, :3]
    elif len(data) >= height * width * 8:
        stride = row_pitch if row_pitch >= width * 8 else width * 8
        raw = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, : width * 8]
        rgba = np.frombuffer(raw.tobytes(), dtype=np.float16).astype(np.float32).reshape((height, width, 4))[:, :, :3]
    else:
        stride = row_pitch if row_pitch >= width else width
        buf = np.frombuffer(data[: height * stride], dtype=np.uint8).reshape((height, stride))[:, :width]
        g8 = np.clip(buf.astype(np.float32) * float(stretch), 0.0, 255.0).astype(np.uint8)
        return np.stack([g8, g8, g8], axis=2)
    hdr = np.maximum(np.nan_to_num(rgba, nan=0.0, posinf=16.0, neginf=0.0), 0.0) * float(stretch)
    mapped = hdr / (1.0 + hdr)
    srgb = np.power(np.clip(mapped, 0.0, 1.0), 1.0 / 2.2)
    return (srgb * 255.0).astype(np.uint8)


def decode_buffer_to_png(
    src_path: str | Path,
    *,
    cache_dir: str | Path | None = None,
    mode: str = "raw",
    stretch: float = 1.0,
    width: int | None = None,
    height: int | None = None,
) -> Path:
    """Decode a `.png`, `.prb1`, or `.raw` buffer into a cached RGB PNG preview."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    if mode not in VALID_MODES:
        raise ValueError(f"invalid decode mode: {mode!r}")
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"buffer not found: {src}")
    factor = max(0.25, min(32.0, float(stretch)))

    if src.suffix.lower() == ".png" and mode == "raw" and abs(factor - 1.0) < 1e-6:
        return src

    cdir = Path(cache_dir) if cache_dir is not None else (src.parent / ".qa_previews")
    cdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{src.name}:{src.stat().st_mtime_ns}:{mode}:{factor:.2f}:{width}:{height}".encode("utf-8")).hexdigest()[:16]
    out_png = cdir / f"{src.stem}_{mode}_{factor:.1f}x_{key}.png"
    if out_png.is_file():
        return out_png

    if src.suffix.lower() == ".png":
        with Image.open(src) as im:
            arr = np.asarray(im.convert("RGB"), dtype=np.float32)
        rgb = np.clip(arr * factor, 0.0, 255.0).astype(np.uint8)
        Image.fromarray(rgb, mode="RGB").save(out_png)
        return out_png

    raw_bytes = src.read_bytes()
    hdr = parse_prb1_header(raw_bytes)
    dxgi_fmt: int | None = None
    if hdr is not None:
        w = int(hdr["width"])
        h = int(hdr["height"])
        pitch = int(hdr["row_pitch"])
        dxgi_fmt = int(hdr["dxgi_format"])
        payload = raw_bytes[int(hdr["payload_offset"]):]
    else:
        if not width or not height:
            raise ValueError("width and height are required for headerless .raw buffers")
        w, h, pitch, payload = int(width), int(height), 0, raw_bytes

    rgb = _decode_raw_array(payload, mode=mode, width=w, height=h, row_pitch=pitch, stretch=factor, dxgi_format=dxgi_fmt)
    Image.fromarray(rgb, mode="RGB").save(out_png)
    return out_png


def list_run_passes(run_dir: str | Path) -> dict[str, Any]:
    """List `pass_manifest.json` entries, `record-*` shader-hash dumps, and `captures/*.png` for a run."""
    rdir = Path(run_dir)
    if not rdir.is_dir():
        raise FileNotFoundError(f"run_dir not found: {rdir}")

    passes: list[dict[str, Any]] = []
    seen: set[str] = set()

    for mf in sorted(rdir.rglob("pass_manifest.json"), key=_natural_key, reverse=True):
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for entry in data.get("passes", []):
            fp = (mf.parent / entry.get("file", "")).resolve()
            if not fp.is_file() or not fp.is_relative_to(rdir.resolve()):
                continue
            rel = fp.relative_to(rdir.resolve()).as_posix()
            seen.add(rel)
            passes.append({
                "name": entry.get("name") or fp.stem,
                "file": rel,
                "shader_hash": entry.get("shader_hash"),
                "dxgi_format": entry.get("dxgi_format"),
                "width": entry.get("width"),
                "height": entry.get("height"),
                "default_mode": entry.get("default_mode") or "raw",
            })

    for cap in list(sorted(rdir.glob("frame-*.png"), key=_natural_key, reverse=True)) + list(sorted(rdir.glob("captures/*.png"), key=_natural_key)):
        rel = cap.relative_to(rdir).as_posix()
        if rel not in seen:
            seen.add(rel)
            passes.append({
                "name": cap.stem,
                "file": rel,
                "shader_hash": None,
                "dxgi_format": "R8G8B8A8_UNORM",
                "width": None,
                "height": None,
                "default_mode": "raw",
            })

    for rec_file in sorted(rdir.glob("record-*/*")):
        if not rec_file.is_file() or rec_file.suffix.lower() not in (".png", ".prb1", ".raw"):
            continue
        rel = rec_file.relative_to(rdir).as_posix()
        if rel not in seen:
            seen.add(rel)
            passes.append({
                "name": f"{rec_file.parent.name}/{rec_file.stem}",
                "file": rel,
                "shader_hash": rec_file.parent.name,
                "dxgi_format": None,
                "width": None,
                "height": None,
                "default_mode": "tonemap" if rec_file.suffix.lower() != ".png" else "raw",
            })

    return {"ok": True, "run": rdir.name, "count": len(passes), "passes": passes}
