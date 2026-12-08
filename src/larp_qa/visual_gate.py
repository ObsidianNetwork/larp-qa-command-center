"""Title-agnostic visual regression scorer (`visual-gate`) for LARP frame captures.

Scores:
- Artifact (A): 16x16 render-res strict pure-black shadow-block voids on an 80x45 grid.
- Artifact (B): Smooth-wall staircase banding (5px plateau -> 3px transition -> 5px plateau).
- Artifact (C): Isolated pinpoint white speckles (delta >= 20 and >= 12 over 3x3 median / MP).

Frames are sorted numerically (`frame-<N>.png` / `picture-<N>.png`) and boot-black frames
(`mean_luma <= 5.0`) are skipped before evenly sampling up to `max_images`.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

FRAME_PNG_RE = re.compile(r"^frame-(\d+)\.png$", re.IGNORECASE)
PIC_NUM_RE = re.compile(r"picture-(\d+)\.png$", re.IGNORECASE)


def _screenshot_sort_key(path: Path) -> tuple[int, int, str]:
    name = path.name
    m = FRAME_PNG_RE.match(name)
    if m:
        return (0, int(m.group(1)), name.lower())
    m = PIC_NUM_RE.search(name)
    if m:
        return (1, int(m.group(1)), name.lower())
    return (2, 0, name.lower())


def find_run_screenshots(run_dir: str | Path) -> list[Path]:
    """Discover captured PNG screenshots in numeric frame order (or accept a single PNG file)."""
    rdir = Path(run_dir)
    if rdir.is_file():
        return [rdir] if rdir.suffix.lower() == ".png" else []
    for sub in ("captures", "frames", "window-pictures"):
        d = rdir / sub
        if d.is_dir():
            pngs = sorted((p for p in d.glob("*.png") if p.is_file()), key=_screenshot_sort_key)
            if pngs:
                return pngs
    return sorted((p for p in rdir.glob("*.png") if p.is_file()), key=_screenshot_sort_key)


def _quick_mean_luma(path: Path) -> float:
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    with Image.open(path) as im:
        rgb = np.asarray(im.convert("RGB").resize((64, 36)), dtype=np.float32)
    return float((0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]).mean())


def score_frame(path: str | Path) -> dict[str, Any]:
    """Score one PNG capture for Artifacts (A), (B), and (C) with HUD corners & toast masked."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    img_path = Path(path)
    with Image.open(img_path) as im:
        rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
    h, w, _ = rgb.shape
    luma = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    # Mask HUD corners (12% margins) + left-mid toast box (x=2..26%, y=25..40%)
    valid = np.ones((h, w), dtype=bool)
    cy, cx = max(1, int(round(h * 0.12))), max(1, int(round(w * 0.12)))
    valid[:cy, :cx] = False
    valid[:cy, w - cx:] = False
    valid[h - cy:, :cx] = False
    valid[h - cy:, w - cx:] = False
    valid[int(round(h * 0.25)):int(round(h * 0.40)), int(round(w * 0.02)):int(round(w * 0.26))] = False

    valid_mp = (int(valid.sum()) or 1) / 1_000_000.0

    # (C) Isolated white speckles over 3x3 median
    speckle_20 = speckle_12 = 0
    if h >= 3 and w >= 3:
        nbrs = np.stack([
            luma[0:h - 2, 0:w - 2], luma[0:h - 2, 1:w - 1], luma[0:h - 2, 2:w],
            luma[1:h - 1, 0:w - 2], luma[1:h - 1, 1:w - 1], luma[1:h - 1, 2:w],
            luma[2:h,     0:w - 2], luma[2:h,     1:w - 1], luma[2:h,     2:w],
        ], axis=0)
        med3 = np.median(nbrs, axis=0)
        center = luma[1:h - 1, 1:w - 1]
        v_in = valid[1:h - 1, 1:w - 1]
        diff = center - med3
        nb8 = np.concatenate([nbrs[:4], nbrs[5:]], axis=0)
        iso = v_in & ((center[None, :, :] - nb8 >= 8.0).sum(axis=0) >= 7)
        speckle_20 = int((iso & (diff >= 20.0)).sum())
        speckle_12 = int((iso & (diff >= 12.0)).sum())

    # (B) Smooth-wall staircase banding (5px plateau -> 3px transition -> 5px plateau)
    step_ge2_per_1k = 0.0
    step_ge3_per_1k = 0.0
    med_delta = 0.0
    if h >= 13 and w >= 13:
        sat = rgb.max(axis=2) - rgb.min(axis=2)
        nbrs_max = np.maximum.reduce([
            luma[0:h - 2, 0:w - 2], luma[0:h - 2, 1:w - 1], luma[0:h - 2, 2:w],
            luma[1:h - 1, 0:w - 2], luma[1:h - 1, 1:w - 1], luma[1:h - 1, 2:w],
            luma[2:h,     0:w - 2], luma[2:h,     1:w - 1], luma[2:h,     2:w],
        ])
        nbrs_min = np.minimum.reduce([
            luma[0:h - 2, 0:w - 2], luma[0:h - 2, 1:w - 1], luma[0:h - 2, 2:w],
            luma[1:h - 1, 0:w - 2], luma[1:h - 1, 1:w - 1], luma[1:h - 1, 2:w],
            luma[2:h,     0:w - 2], luma[2:h,     1:w - 1], luma[2:h,     2:w],
        ])
        smooth = np.zeros((h, w), dtype=bool)
        smooth[1:h - 1, 1:w - 1] = (
            valid[1:h - 1, 1:w - 1]
            & (luma[1:h - 1, 1:w - 1] >= 20.0)
            & (luma[1:h - 1, 1:w - 1] <= 190.0)
            & ((nbrs_max - nbrs_min) <= 14.0)
            & (sat[1:h - 1, 1:w - 1] <= 40.0)
        )
        h_a = np.stack([luma[:, k:w - 12 + k] for k in range(5)], axis=0)
        h_b = np.stack([luma[:, k:w - 12 + k] for k in range(8, 13)], axis=0)
        h_sm = smooth[:, 6:w - 6]
        h_flat = h_sm & ((h_a.max(axis=0) - h_a.min(axis=0)) <= 2.0) & ((h_b.max(axis=0) - h_b.min(axis=0)) <= 2.0)
        h_delta = np.abs(h_b.mean(axis=0) - h_a.mean(axis=0))
        h_steps = h_delta[h_flat & (h_delta >= 2.0) & (h_delta <= 12.0)]

        v_a = np.stack([luma[k:h - 12 + k, :] for k in range(5)], axis=0)
        v_b = np.stack([luma[k:h - 12 + k, :] for k in range(8, 13)], axis=0)
        v_sm = smooth[6:h - 6, :]
        v_flat = v_sm & ((v_a.max(axis=0) - v_a.min(axis=0)) <= 2.0) & ((v_b.max(axis=0) - v_b.min(axis=0)) <= 2.0)
        v_delta = np.abs(v_b.mean(axis=0) - v_a.mean(axis=0))
        v_steps = v_delta[v_flat & (v_delta >= 2.0) & (v_delta <= 12.0)]

        denom = int(h_sm.sum() + v_sm.sum())
        if denom > 0:
            all_steps = np.concatenate([h_steps, v_steps]) if (h_steps.size or v_steps.size) else np.array([], dtype=np.float32)
            if all_steps.size > 0:
                ge3 = all_steps[all_steps >= 3.0]
                step_ge2_per_1k = round(1000.0 * float(all_steps.size) / float(denom), 2)
                step_ge3_per_1k = round(1000.0 * float(ge3.size) / float(denom), 2)
                med_delta = round(float(np.median(all_steps)), 2)

    # (A) 80x45 grid strict pure-black shadow blocks
    gx, gy = 80, 45
    strict_coords: list[list[int]] = []
    lit_adj_dark = 0
    if w >= gx and h >= gy:
        ys = np.linspace(0, h, gy + 1, dtype=int)
        xs = np.linspace(0, w, gx + 1, dtype=int)
        t_mean = np.zeros((gy, gx), dtype=np.float32)
        t_zf = np.zeros((gy, gx), dtype=np.float32)
        t_valid = np.zeros((gy, gx), dtype=bool)
        for j in range(gy):
            y0, y1 = ys[j], ys[j + 1]
            for i in range(gx):
                x0, x1 = xs[i], xs[i + 1]
                if not valid[y0:y1, x0:x1].all():
                    continue
                patch = luma[y0:y1, x0:x1]
                t_valid[j, i] = True
                t_mean[j, i] = float(patch.mean())
                t_zf[j, i] = float((patch <= 3.0).mean())
        for j in range(1, gy - 1):
            for i in range(1, gx - 1):
                if not t_valid[j, i]:
                    continue
                nbs = [t_mean[jj, ii] for jj, ii in ((j - 1, i), (j + 1, i), (j, i - 1), (j, i + 1)) if t_valid[jj, ii]]
                if not nbs:
                    continue
                nb_max = max(nbs)
                if t_mean[j, i] <= 3.0 and t_zf[j, i] >= 0.80 and nb_max >= 20.0:
                    strict_coords.append([i, j])
                elif t_mean[j, i] <= 4.5 and nb_max >= 18.0:
                    lit_adj_dark += 1

    return {
        "name": img_path.name,
        "size": [w, h],
        "mean_luma": round(float(luma.mean()), 2),
        "artifact_c_speckles": {
            "iso_white_ge20": speckle_20,
            "per_mp_ge20": round(speckle_20 / valid_mp, 1),
            "iso_white_ge12": speckle_12,
            "per_mp_ge12": round(speckle_12 / valid_mp, 1),
        },
        "artifact_b_banding": {
            "step_ge2_per_1k": step_ge2_per_1k,
            "step_ge3_per_1k": step_ge3_per_1k,
            "med_delta": med_delta,
        },
        "artifact_a_shadow_blocks": {
            "grid": [gx, gy],
            "strict_black_tiles": len(strict_coords),
            "lit_adj_dark_tiles": lit_adj_dark,
            "strict_black_coords": strict_coords[:16],
        },
    }


def score_run_artifacts(
    run_dir: str | Path,
    *,
    max_images: int = 5,
    min_mean_luma: float = 5.0,
) -> dict[str, Any]:
    """Score up to `max_images` evenly-sampled 3D PNGs in `run_dir`."""
    pngs = find_run_screenshots(run_dir)
    if not pngs:
        return {"present": False, "scored_count": 0, "skipped_dark_frames": 0, "images": []}
    lit: list[Path] = []
    skipped = 0
    for p in pngs:
        try:
            if _quick_mean_luma(p) > min_mean_luma:
                lit.append(p)
            else:
                skipped += 1
        except Exception:
            continue
    pool = lit if lit else pngs
    if len(pool) > max_images:
        idxs = [int(round(k * (len(pool) - 1) / (max_images - 1))) for k in range(max_images)]
        sample = [pool[i] for i in sorted(set(idxs))]
    else:
        sample = pool
    scored = [score_frame(p) for p in sample]
    return {
        "present": True,
        "scored_count": len(scored),
        "skipped_dark_frames": skipped,
        "max_speckle_per_mp_20": max(s["artifact_c_speckles"]["per_mp_ge20"] for s in scored),
        "max_banding_step_ge2_per_1k": max(s["artifact_b_banding"]["step_ge2_per_1k"] for s in scored),
        "max_strict_black_tiles": max(s["artifact_a_shadow_blocks"]["strict_black_tiles"] for s in scored),
        "images": scored,
    }
