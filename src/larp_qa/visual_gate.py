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
SHIMMER_PNG_RE = re.compile(r"^shimmer-(\d+)\.png$", re.IGNORECASE)


def _screenshot_sort_key(path: Path) -> tuple[int, int, str]:
    name = path.name
    m = FRAME_PNG_RE.match(name)
    if m:
        return (0, int(m.group(1)), name.lower())
    m = PIC_NUM_RE.search(name)
    if m:
        return (1, int(m.group(1)), name.lower())
    m = SHIMMER_PNG_RE.match(name)
    if m:
        return (1, int(m.group(1)), name.lower())
    return (2, 0, name.lower())


def find_shimmer_burst(run_dir: str | Path) -> list[Path]:
    """Discover consecutive static-pose shimmer burst PNGs (`shimmer/*.png` or `shimmer-*.png`)."""
    rdir = Path(run_dir)
    if not rdir.is_dir():
        return []
    sh_dir = rdir / "shimmer"
    if sh_dir.is_dir():
        pngs = sorted((p for p in sh_dir.glob("*.png") if p.is_file()), key=_screenshot_sort_key)
        if pngs:
            return pngs
    for sub in (rdir, rdir / "captures"):
        if sub.is_dir():
            pngs = sorted((p for p in sub.glob("shimmer-*.png") if p.is_file()), key=_screenshot_sort_key)
            if pngs:
                return pngs
    return []


def _build_valid_mask(h: int, w: int, mask_rects: list[tuple[float, float, float, float]] | None = None) -> Any:
    """Mask HUD corners (12% margins), left-mid toast box, and optional normalized/pixel UI/TV rects."""
    import numpy as np  # noqa: PLC0415

    valid = np.ones((h, w), dtype=bool)
    cy, cx = max(1, int(round(h * 0.12))), max(1, int(round(w * 0.12)))
    valid[:cy, :cx] = False
    valid[:cy, w - cx:] = False
    valid[h - cy:, :cx] = False
    valid[h - cy:, w - cx:] = False
    valid[int(round(h * 0.25)):int(round(h * 0.40)), int(round(w * 0.02)):int(round(w * 0.26))] = False
    for rect in mask_rects or []:
        if len(rect) != 4:
            continue
        x0, y0, x1, y1 = [float(v) for v in rect]
        if 0.0 <= x0 <= 1.0 and 0.0 <= y0 <= 1.0 and 0.0 <= x1 <= 1.0 and 0.0 <= y1 <= 1.0:
            ix0, iy0 = int(round(x0 * w)), int(round(y0 * h))
            ix1, iy1 = int(round(x1 * w)), int(round(y1 * h))
        else:
            ix0, iy0, ix1, iy1 = int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))
        ix0, ix1 = max(0, min(w, min(ix0, ix1))), max(0, min(w, max(ix0, ix1)))
        iy0, iy1 = max(0, min(h, min(iy0, iy1))), max(0, min(h, max(iy0, iy1)))
        if ix1 > ix0 and iy1 > iy0:
            valid[iy0:iy1, ix0:ix1] = False
    return valid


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
    valid = _build_valid_mask(h, w)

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
    out: dict[str, Any] = {
        "present": True,
        "scored_count": len(scored),
        "skipped_dark_frames": skipped,
        "max_speckle_per_mp_20": max(s["artifact_c_speckles"]["per_mp_ge20"] for s in scored),
        "max_banding_step_ge2_per_1k": max(s["artifact_b_banding"]["step_ge2_per_1k"] for s in scored),
        "max_strict_black_tiles": max(s["artifact_a_shadow_blocks"]["strict_black_tiles"] for s in scored),
        "images": scored,
    }
    burst = find_shimmer_burst(run_dir)
    if len(burst) >= 2:
        heatmap_out = Path(run_dir) / "shimmer_heatmap.png"
        out["artifact_d_shimmer"] = score_shimmer_burst(burst, out_heatmap_png=heatmap_out)
    return out


def _render_red_hot_shimmer_rgba(mag_01: Any) -> Any:
    """Map normalized `[0, 1]` shimmer magnitude to a red-hot RGBA heatmap (transparent when calm)."""
    import numpy as np  # noqa: PLC0415

    m = np.clip(mag_01.astype(np.float32), 0.0, 1.0)
    r = np.clip(m * 2.5, 0.0, 1.0)
    g = np.clip((m - 0.35) * 2.4, 0.0, 1.0)
    b = np.clip((m - 0.72) * 3.5, 0.0, 1.0)
    a = np.where(m <= 0.04, 0.0, np.clip(0.25 + m * 0.75, 0.0, 1.0))
    return (np.stack([r, g, b, a], axis=2) * 255.0).astype(np.uint8)


def score_shimmer_burst(
    frame_paths: list[str | Path],
    *,
    out_heatmap_png: str | Path | None = None,
    threshold_delta: float = 6.0,
    mask_rects: list[tuple[float, float, float, float]] | None = None,
    gain: float = 6.0,
) -> dict[str, Any]:
    """Score Artifact (D) Temporal Shimmer across consecutive static-pose PNGs and render red-hot heatmap PNG."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    paths = [Path(p) for p in frame_paths if Path(p).is_file()]
    if len(paths) < 2:
        raise ValueError("score_shimmer_burst requires at least 2 consecutive PNG frames")

    lumas: list[Any] = []
    base_size: tuple[int, int] | None = None
    for p in paths:
        with Image.open(p) as im:
            rgb_im = im.convert("RGB")
            if base_size is None:
                base_size = rgb_im.size
            elif rgb_im.size != base_size:
                rgb_im = rgb_im.resize(base_size, Image.Resampling.BILINEAR)
            arr = np.asarray(rgb_im, dtype=np.float32)
            luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
            lumas.append(luma)

    stack = np.stack(lumas, axis=0)  # (T, H, W)
    _, h, w = stack.shape
    valid = _build_valid_mask(h, w, mask_rects=mask_rects)

    consec_diff = np.abs(stack[1:] - stack[:-1])  # (T-1, H, W)
    mean_temp_diff = np.mean(consec_diff, axis=0)
    max_temp_diff = np.max(consec_diff, axis=0)
    temp_std = np.std(stack, axis=0)

    v_diff = mean_temp_diff[valid]
    v_std = temp_std[valid]
    mean_abs_diff = float(np.mean(v_diff)) if v_diff.size else 0.0
    p95_abs_diff = float(np.percentile(v_diff, 95)) if v_diff.size else 0.0
    mean_std = float(np.mean(v_std)) if v_std.size else 0.0
    max_std = float(np.max(v_std)) if v_std.size else 0.0
    pct_gt_thresh = (100.0 * float(np.mean(v_diff >= float(threshold_delta)))) if v_diff.size else 0.0
    pct_gt_12 = (100.0 * float(np.mean(v_diff >= 12.0))) if v_diff.size else 0.0
    shimmer_index = round(min(100.0, mean_abs_diff * 4.0 + pct_gt_thresh * 1.5), 2)

    # Locate top shimmering tiles on a coarse 16x9 grid
    hot_rois: list[dict[str, Any]] = []
    gx, gy = min(16, w), min(9, h)
    if gx >= 1 and gy >= 1:
        ys = np.linspace(0, h, gy + 1, dtype=int)
        xs = np.linspace(0, w, gx + 1, dtype=int)
        cands: list[tuple[float, int, int, int, int]] = []
        for j in range(gy):
            for i in range(gx):
                y0, y1, x0, x1 = int(ys[j]), int(ys[j + 1]), int(xs[i]), int(xs[i + 1])
                patch_v = valid[y0:y1, x0:x1]
                if not patch_v.any():
                    continue
                sc = float(np.mean(mean_temp_diff[y0:y1, x0:x1][patch_v]))
                if sc >= 1.5:
                    cands.append((sc, x0, y0, x1 - x0, y1 - y0))
        cands.sort(key=lambda item: item[0], reverse=True)
        for sc, x0, y0, rw, rh in cands[:5]:
            hot_rois.append({"x": x0, "y": y0, "w": rw, "h": rh, "mean_temporal_diff": round(sc, 2)})

    heatmap_path_str: str | None = None
    if out_heatmap_png is not None:
        out_p = Path(out_heatmap_png)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        masked_score = np.where(valid, np.maximum(mean_temp_diff, temp_std), 0.0)
        mag = np.clip((masked_score * float(gain)) / 255.0, 0.0, 1.0)
        rgba = _render_red_hot_shimmer_rgba(mag)
        Image.fromarray(rgba, mode="RGBA").save(out_p)
        heatmap_path_str = str(out_p)

    return {
        "ok": True,
        "frame_count": len(paths),
        "size": [w, h],
        "shimmer_index": shimmer_index,
        "mean_abs_temporal_diff": round(mean_abs_diff, 3),
        "p95_abs_temporal_diff": round(p95_abs_diff, 3),
        "mean_temporal_stddev": round(mean_std, 3),
        "max_temporal_stddev": round(max_std, 3),
        "pct_shimmer_gt_thresh": round(pct_gt_thresh, 3),
        "pct_shimmer_gt12": round(pct_gt_12, 3),
        "threshold_delta": float(threshold_delta),
        "hot_rois": hot_rois,
        "heatmap_path": heatmap_path_str,
    }
