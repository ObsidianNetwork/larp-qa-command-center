"""Pure-NumPy/Pillow 4x zoomed visual diff generator & clean-room PR evidence packager."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from larp_qa import presentmon, visual_gate


def _is_inside_git_repo(path: Path) -> bool:
    cur = path.resolve()
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return True
    return False


def _load_rgb_array(path: Path, *, stretch: float = 1.0) -> Any:
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    with Image.open(path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    if abs(float(stretch) - 1.0) > 1e-6:
        arr = np.clip(arr * float(stretch), 0.0, 255.0)
    return arr


def _box_mean_2d(img: Any, win: int) -> Any:
    import numpy as np  # noqa: PLC0415

    h, w = img.shape
    k = max(1, min(win, h, w))
    if k <= 1:
        return img.copy()
    pad_y = k // 2
    pad_x = k // 2
    padded = np.pad(img.astype(np.float64), ((pad_y, k - 1 - pad_y), (pad_x, k - 1 - pad_x)), mode="edge")
    cs = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
    cs[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
    total = cs[k:, k:] - cs[:-k, k:] - cs[k:, :-k] + cs[:-k, :-k]
    return total / float(k * k)


def compute_ssim(a_rgb: Any, b_rgb: Any, *, window: int = 11) -> float:
    """Compute pure-NumPy windowed luminance SSIM in `[0, 1]` (or `[-1, 1]` edge)."""
    import numpy as np  # noqa: PLC0415

    a = 0.2126 * a_rgb[:, :, 0] + 0.7152 * a_rgb[:, :, 1] + 0.0722 * a_rgb[:, :, 2]
    b = 0.2126 * b_rgb[:, :, 0] + 0.7152 * b_rgb[:, :, 1] + 0.0722 * b_rgb[:, :, 2]
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2

    mu_a = _box_mean_2d(a, window)
    mu_b = _box_mean_2d(b, window)
    mu_a2 = mu_a * mu_a
    mu_b2 = mu_b * mu_b
    mu_ab = mu_a * mu_b

    sig_a2 = np.maximum(0.0, _box_mean_2d(a * a, window) - mu_a2)
    sig_b2 = np.maximum(0.0, _box_mean_2d(b * b, window) - mu_b2)
    sig_ab = _box_mean_2d(a * b, window) - mu_ab

    num = (2.0 * mu_ab + c1) * (2.0 * sig_ab + c2)
    den = (mu_a2 + mu_b2 + c1) * (sig_a2 + sig_b2 + c2)
    ssim_map = num / np.maximum(den, 1e-12)
    return round(float(np.mean(ssim_map)), 6)


def _align_pair(a: Any, b: Any) -> tuple[Any, Any]:
    from PIL import Image  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    if a.shape == b.shape:
        return a, b
    th, tw = a.shape[0], a.shape[1]
    im_b = Image.fromarray(np.clip(b, 0.0, 255.0).astype(np.uint8), mode="RGB").resize((tw, th), Image.Resampling.BILINEAR)
    return a, np.asarray(im_b, dtype=np.float32)


def compute_image_metrics(
    base_path: str | Path,
    head_path: str | Path,
    *,
    stretch: float = 1.0,
) -> dict[str, Any]:
    """Compute SSIM, PSNR, MAE, RMSE, max abs diff, and changed pixel percentages."""
    import math  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    bp, hp = Path(base_path), Path(head_path)
    if not bp.is_file():
        raise FileNotFoundError(f"base image not found: {bp}")
    if not hp.is_file():
        raise FileNotFoundError(f"head image not found: {hp}")

    a = _load_rgb_array(bp, stretch=stretch)
    b = _load_rgb_array(hp, stretch=stretch)
    a, b = _align_pair(a, b)

    diff = np.abs(a - b)
    mse = float(np.mean((a - b) ** 2))
    rmse = math.sqrt(mse)
    mae = float(np.mean(diff))
    max_diff = float(np.max(diff))
    psnr = 99.99 if mse <= 1e-9 else round(20.0 * math.log10(255.0 / rmse), 2)
    pix_max = np.max(diff, axis=2)
    pct_gt2 = round(100.0 * float(np.mean(pix_max > 2.0)), 3)
    pct_gt10 = round(100.0 * float(np.mean(pix_max > 10.0)), 3)
    ssim = compute_ssim(a, b)

    return {
        "ok": True,
        "base": bp.name,
        "head": hp.name,
        "size": [int(a.shape[1]), int(a.shape[0])],
        "stretch": float(stretch),
        "ssim": ssim,
        "psnr_db": psnr,
        "mae": round(mae, 3),
        "rmse": round(rmse, 3),
        "max_abs_diff": round(max_diff, 1),
        "pct_changed_gt2": pct_gt2,
        "pct_changed_gt10": pct_gt10,
    }


def find_worst_rois(
    a_rgb: Any,
    b_rgb: Any,
    *,
    crop_size: int = 96,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """Locate top-K non-overlapping ROIs ranked by MSE."""
    import numpy as np  # noqa: PLC0415

    h, w, _ = a_rgb.shape
    cw = min(max(16, int(crop_size)), w)
    ch = min(max(16, int(crop_size)), h)
    sq = np.mean((a_rgb - b_rgb) ** 2, axis=2)
    step_x = max(8, cw // 2)
    step_y = max(8, ch // 2)

    cands: list[tuple[float, int, int]] = []
    for y in range(0, max(1, h - ch + 1), step_y):
        for x in range(0, max(1, w - cw + 1), step_x):
            score = float(np.mean(sq[y : y + ch, x : x + cw]))
            cands.append((score, x, y))
    if not cands:
        cands.append((float(np.mean(sq)), 0, 0))
    cands.sort(key=lambda item: item[0], reverse=True)

    picked: list[dict[str, Any]] = []
    for score, x, y in cands:
        overlaps = any(
            abs(x - p["x"]) < cw and abs(y - p["y"]) < ch
            for p in picked
        )
        if overlaps:
            continue
        picked.append({"x": int(x), "y": int(y), "w": int(cw), "h": int(ch), "mse": round(score, 3)})
        if len(picked) >= max(1, int(top_k)):
            break
    return picked


def _heatmap_rgb(diff_rgb: Any, gain: float = 4.0) -> Any:
    import numpy as np  # noqa: PLC0415

    mag = np.clip(np.max(diff_rgb, axis=2) * gain / 255.0, 0.0, 1.0)
    r = np.clip(mag * 3.0, 0.0, 1.0)
    g = np.clip(mag * 3.0 - 1.0, 0.0, 1.0)
    b = np.clip(mag * 3.0 - 2.0, 0.0, 1.0)
    return (np.stack([r, g, b], axis=2) * 255.0).astype(np.uint8)


def render_zoomed_diff_crop(
    base_path: str | Path,
    head_path: str | Path,
    out_png: str | Path,
    *,
    roi: tuple[int, int, int, int] | None = None,
    crop_size: int = 96,
    zoom: int = 4,
    stretch: float = 1.0,
    diff_gain: float = 4.0,
) -> dict[str, Any]:
    """Generate a side-by-side `Base | Head | Diff Heatmap` PNG zoomed via nearest-neighbor."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image, ImageDraw  # noqa: PLC0415

    bp, hp, op = Path(base_path), Path(head_path), Path(out_png)
    a = _load_rgb_array(bp, stretch=stretch)
    b = _load_rgb_array(hp, stretch=stretch)
    a, b = _align_pair(a, b)
    h, w, _ = a.shape

    if roi is not None:
        rx, ry, rw, rh = roi
        x = max(0, min(w - 1, int(rx)))
        y = max(0, min(h - 1, int(ry)))
        cw = max(8, min(w - x, int(rw)))
        ch = max(8, min(h - y, int(rh)))
        roi_info = {"x": x, "y": y, "w": cw, "h": ch}
    else:
        top = find_worst_rois(a, b, crop_size=crop_size, top_k=1)[0]
        x, y, cw, ch = top["x"], top["y"], top["w"], top["h"]
        roi_info = top

    ca = np.clip(a[y : y + ch, x : x + cw], 0.0, 255.0).astype(np.uint8)
    cb = np.clip(b[y : y + ch, x : x + cw], 0.0, 255.0).astype(np.uint8)
    cdiff = _heatmap_rgb(np.abs(a[y : y + ch, x : x + cw] - b[y : y + ch, x : x + cw]), gain=diff_gain)

    zf = max(1, min(16, int(zoom)))
    tw, th = cw * zf, ch * zf
    p_a = Image.fromarray(ca, mode="RGB").resize((tw, th), Image.Resampling.NEAREST)
    p_b = Image.fromarray(cb, mode="RGB").resize((tw, th), Image.Resampling.NEAREST)
    p_d = Image.fromarray(cdiff, mode="RGB").resize((tw, th), Image.Resampling.NEAREST)

    pad = 12
    header_h = 28
    canvas_w = tw * 3 + pad * 4
    canvas_h = th + header_h + pad * 2
    canvas = Image.new("RGB", (canvas_w, canvas_h), (14, 20, 30))
    draw = ImageDraw.Draw(canvas)

    labels = [
        f"Base {zf}x ({x},{y} {cw}x{ch})",
        f"Head {zf}x (stretch {stretch:g}x)",
        f"Diff Heatmap x{diff_gain:g}",
    ]
    panels = (p_a, p_b, p_d)
    for idx, (lbl, pan) in enumerate(zip(labels, panels)):
        px = pad + idx * (tw + pad)
        py = header_h + pad
        draw.text((px, 8), lbl, fill=(226, 232, 240))
        canvas.paste(pan, (px, py))

    op.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(op)
    metrics = compute_image_metrics(bp, hp, stretch=stretch)
    return {
        "ok": True,
        "out_png": str(op),
        "zoom": zf,
        "roi": roi_info,
        "canvas_size": [canvas_w, canvas_h],
        "metrics": metrics,
    }


def _match_screenshot_pairs(base_dir: Path, head_dir: Path, max_pairs: int = 3) -> list[tuple[Path, Path]]:
    b_imgs = visual_gate.find_run_screenshots(base_dir)
    h_imgs = visual_gate.find_run_screenshots(head_dir)
    if not b_imgs or not h_imgs:
        return []
    h_by_name = {p.name.lower(): p for p in h_imgs}
    pairs: list[tuple[Path, Path]] = []
    for bp in b_imgs:
        hp = h_by_name.get(bp.name.lower())
        if hp is not None:
            pairs.append((bp, hp))
    if not pairs:
        n = min(len(b_imgs), len(h_imgs))
        pairs = list(zip(b_imgs[:n], h_imgs[:n]))
    if len(pairs) > max_pairs:
        idxs = [int(round(k * (len(pairs) - 1) / (max_pairs - 1))) for k in range(max_pairs)]
        pairs = [pairs[i] for i in sorted(set(idxs))]
    return pairs


def package_pr_evidence(
    base_run: str | Path,
    head_run: str | Path,
    out_dir: str | Path,
    *,
    title: str = "PR Performance & Visual Evidence",
    base_label: str = "Base",
    head_label: str = "Head",
    zoom: int = 4,
    stretch: float = 1.0,
    max_pairs: int = 3,
    allow_inside_git: bool = False,
) -> dict[str, Any]:
    """Build a clean-room PR evidence bundle (`PR_EVIDENCE.md` + 4x NN crops) outside any git repo."""
    bdir, hdir, odir = Path(base_run), Path(head_run), Path(out_dir).resolve()
    if not allow_inside_git and _is_inside_git_repo(odir):
        raise ValueError(f"refused writing PR evidence inside a git repository: {odir}")

    odir.mkdir(parents=True, exist_ok=True)
    crops_dir = odir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    comp: dict[str, Any] | None = None
    try:
        comp = presentmon.compare_runs(bdir, hdir)
    except Exception:
        comp = None

    vis_base = visual_gate.score_run_artifacts(bdir) if bdir.is_dir() else {"present": False}
    vis_head = visual_gate.score_run_artifacts(hdir) if hdir.is_dir() else {"present": False}

    crop_results: list[dict[str, Any]] = []
    for idx, (bp, hp) in enumerate(_match_screenshot_pairs(bdir, hdir, max_pairs=max_pairs), 1):
        out_png = crops_dir / f"diff_{idx:02d}_{bp.stem}_vs_{hp.stem}_{zoom}x.png"
        crop_results.append(render_zoomed_diff_crop(bp, hp, out_png, zoom=zoom, stretch=stretch))

    lines = [
        f"## {title}",
        "",
        f"- **Baseline:** `{bdir.name}`",
        f"- **Head:** `{hdir.name}`",
        "",
    ]
    if comp is not None:
        lines.append("### Before / After Performance & Telemetry")
        lines.append("")
        lines.append(presentmon.format_compare_markdown(comp, base_label=base_label, head_label=head_label).rstrip())
        lines.append("")

    if vis_base.get("present") or vis_head.get("present"):
        lines.extend([
            "### Visual Regression Gate (`(A)` Shadow Blocks / `(B)` Banding / `(C)` Speckles)",
            "",
            "| Run | Scored Frames | Max Strict Black Tiles (A) | Max Banding /1k (B) | Max Speckles/MP >=20 (C) |",
            "|---|---:|---:|---:|---:|",
            f"| {base_label} | {vis_base.get('scored_count', 0)} | {vis_base.get('max_strict_black_tiles', 'n/a')} | {vis_base.get('max_banding_step_ge2_per_1k', 'n/a')} | {vis_base.get('max_speckle_per_mp_20', 'n/a')} |",
            f"| {head_label} | {vis_head.get('scored_count', 0)} | {vis_head.get('max_strict_black_tiles', 'n/a')} | {vis_head.get('max_banding_step_ge2_per_1k', 'n/a')} | {vis_head.get('max_speckle_per_mp_20', 'n/a')} |",
            "",
        ])

    if crop_results:
        lines.extend([
            f"### {zoom}x Nearest-Neighbor Visual Diff Crops",
            "",
            "| Crop Sheet | SSIM | PSNR (dB) | MAE | Changed >2 (%) | ROI |",
            "|---|---:|---:|---:|---:|---|",
        ])
        for cr in crop_results:
            m = cr["metrics"]
            r = cr["roi"]
            cname = Path(cr["out_png"]).name
            lines.append(
                f"| `{cname}` | {m['ssim']} | {m['psnr_db']} | {m['mae']} | {m['pct_changed_gt2']}% | `({r['x']},{r['y']} {r['w']}x{r['h']})` |"
            )
        lines.append("")
        lines.append("> Note: attach generated `crops/*.png` files directly in the GitHub PR UI or private Linear issue; keep real captures outside git.")
        lines.append("")

    md_path = odir / "PR_EVIDENCE.md"
    md_text = "\n".join(lines)
    md_path.write_text(md_text, encoding="utf-8", newline="\n")

    manifest = {
        "ok": True,
        "out_dir": str(odir),
        "markdown_path": str(md_path),
        "crop_count": len(crop_results),
        "crops": crop_results,
        "compare": comp,
        "visual_gate": {"base": vis_base, "head": vis_head},
    }
    (odir / "pr_evidence_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest
