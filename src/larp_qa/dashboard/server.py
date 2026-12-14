"""Localhost-only (`127.0.0.1`) 5-tab HTTP + SSE server for `larp-qa-command-center`.

Security invariants:
- Binds strictly to `127.0.0.1` / `localhost`.
- Enforces loopback `Host` header (`403` on non-loopback).
- Enforces same-origin `Origin` / `Sec-Fetch-Site` check on all `POST` endpoints (`403` on cross-origin).
- Enforces `Path.is_relative_to` containment on all run, pass, diff, and image routes.
"""

from __future__ import annotations

import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from larp_qa import (
    __version__,
    bisect,
    copilot,
    mcp_server,
    pass_viewer,
    pr_watch,
    presentmon,
    seal,
    triage,
    visual_diff,
    visual_gate,
    visual_sidecar,
    voice_lint,
    workers,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _is_loopback_host(host_header: str | None) -> bool:
    if not host_header:
        return True
    h = host_header.strip().lower()
    host = (h.split("]")[0] + "]") if h.startswith("[") else h.split(":")[0]
    return host in _ALLOWED_HOSTS


def _is_same_origin_post(headers: Any) -> bool:
    sfs = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return False
    origin = (headers.get("Origin") or "").strip()
    if origin:
        parsed = urlparse(origin)
        if not _is_loopback_host(parsed.netloc):
            return False
    return True


_CACHE_LOCK = threading.Lock()
_BUILD_CACHE: dict[Path, tuple[int, dict[str, Any]]] = {}
_RUN_CACHE: dict[Path, tuple[int, dict[str, Any]]] = {}


def _dir_sig(d: Path) -> int:
    sig = 0
    files: list[Path] = [
        d / name
        for name in (
            "larp-seal.json",
            "presentmon.csv",
            "mangohud.csv",
            "telemetry.jsonl",
            "play.log",
            "session.log",
            "copilot_summary.json",
            "batch_4scene_summary.json",
            "pass_manifest.json",
        )
    ]
    if d.is_dir():
        files.extend(sorted(d.glob("*_presentmon.csv")))
        files.extend(sorted(d.glob("*mangohud*.csv")))
        files.extend(sorted(d.glob("*.csv")))
        files.extend(sorted(d.glob("passes-*/pass_manifest.json")))
        files.extend(sorted(d.glob("frame-*.png")))
        files.extend(sorted(d.glob("minixs-play-*.log")))
    for p in files:
        if p.is_file():
            try:
                st = p.stat()
                sig ^= hash((p.name, p.parent.name, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
    return sig


def collect_builds(builds_dir: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not builds_dir.is_dir():
        return out
    seal_files: list[Path] = []
    root_seal = builds_dir / "larp-seal.json"
    if root_seal.is_file():
        seal_files.append(root_seal)
    seal_files.extend(sorted(builds_dir.glob("*/larp-seal.json")))
    seen_dirs: set[Path] = set()
    for sf in seal_files:
        bdir = sf.parent.resolve()
        if bdir in seen_dirs:
            continue
        seen_dirs.add(bdir)
        sig = _dir_sig(bdir)
        with _CACHE_LOCK:
            cached = _BUILD_CACHE.get(bdir)
            if cached is not None and cached[0] == sig:
                out.append(cached[1])
                continue
        chk = seal.check_seal(bdir)
        entry = {
            "tag": chk["checks"].get("tag") or bdir.name,
            "commit_sha": chk["checks"].get("commit_sha"),
            "ok": chk["ok"],
            "mimalloc_policy": chk["checks"].get("mimalloc_policy"),
            "mi_malloc_imports": chk["checks"].get("mi_malloc_imports"),
            "shader_replace_count": chk["checks"].get("shader_replace_count"),
            "errors": chk["errors"],
        }
        with _CACHE_LOCK:
            _BUILD_CACHE[bdir] = (sig, entry)
        out.append(entry)
    return out


def _flat_root_build_names(builds_dir: Path) -> tuple[str, ...]:
    root_seal = builds_dir / "larp-seal.json"
    if not root_seal.is_file():
        return ()
    names = [builds_dir.name]
    try:
        tag = json.loads(root_seal.read_text(encoding="utf-8", errors="replace")).get("tag")
        if isinstance(tag, str) and tag.strip() and tag.strip() not in names:
            names.insert(0, tag.strip())
    except (OSError, json.JSONDecodeError):
        pass
    return tuple(names)


def collect_runs(
    builds_dir: Path,
    runs_dir: Path | None = None,
    copilot_dir: Path | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    sources: list[tuple[str, Path]] = []
    if builds_dir.is_dir():
        flat_names = _flat_root_build_names(builds_dir)
        if flat_names and (builds_dir / "runs").is_dir():
            for rdir in sorted((builds_dir / "runs").iterdir()):
                if rdir.is_dir():
                    sources.append((flat_names[0], rdir))
        for rdir in sorted(builds_dir.glob("*/runs/*")):
            if rdir.is_dir():
                sources.append((rdir.parent.parent.name, rdir))
    if runs_dir is not None and runs_dir.is_dir():
        for rdir in sorted(runs_dir.iterdir()):
            if rdir.is_dir():
                sources.append(("_runs", rdir))
    if copilot_dir is not None and copilot_dir.is_dir():
        for rdir in sorted(copilot_dir.iterdir()):
            if rdir.is_dir() and rdir.name not in ("waypoints", "pr-evidence", ".qa_diff_cache"):
                sources.append(("_copilot", rdir))
    for bname, rdir in sources:
        sig = _dir_sig(rdir)
        with _CACHE_LOCK:
            cached = _RUN_CACHE.get(rdir)
            if cached is not None and cached[0] == sig:
                out.append({**cached[1], "build": bname})
                continue
        tri = triage.triage_run(rdir)
        pm: dict[str, Any] | None = None
        try:
            pm = presentmon.summarize_run(rdir)
        except FileNotFoundError:
            pm = None
        pl = tri.get("play_log") or {}
        prep_3d = (pl.get("frame_3d") or {}).get("prep_3d_med_ms") if pl.get("present") else None
        if pm and pm.get("cpu_busy_med_ms") is not None and prep_3d is not None:
            pm["non_prep_cpu_ms"] = round(float(pm["cpu_busy_med_ms"]) - float(prep_3d), 2)
        entry = {
            "build": bname,
            "run": rdir.name,
            "verdict": tri["verdict"],
            "crashes": tri["crash_count"],
            "telemetry": tri["telemetry"],
            "play_log": pl,
            "presentmon": pm,
        }
        with _CACHE_LOCK:
            _RUN_CACHE[rdir] = (sig, entry)
        out.append(entry)
    return out


def make_server(
    builds_dir: str | Path,
    *,
    runs_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
    copilot_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a localhost-only `ThreadingHTTPServer` for the 5-tab QA dashboard."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"refused non-loopback bind host: {host!r}")
    root = Path(builds_dir).resolve()
    rroot = Path(runs_dir).resolve() if runs_dir else None
    froot = Path(fixtures_dir).resolve() if fixtures_dir else (root / "fixtures")
    croot = Path(copilot_dir).resolve() if copilot_dir else (root / "copilot")
    state_lock = threading.Lock()
    vis_inbox = visual_sidecar.VisualInboxStore(croot / "visual_inbox")
    copilot_state: dict[str, Any] = {"busy": False, "last_scene": None, "last_result": None, "batch_progress": None}

    def _resolve_run(build: str, run: str) -> Path | None:
        if not build or not run:
            return None
        if build == "_runs" and rroot is not None:
            cand_r = (rroot / run).resolve()
            if cand_r.is_relative_to(rroot) and cand_r.is_dir():
                return cand_r
        cand = (root / build / "runs" / run).resolve()
        if cand.is_relative_to(root) and cand.is_dir():
            return cand
        if build in _flat_root_build_names(root):
            cand_flat = (root / "runs" / run).resolve()
            if cand_flat.is_relative_to(root) and cand_flat.is_dir():
                return cand_flat
        if build == "_copilot":
            cand2 = (croot / run).resolve()
            if cand2.is_relative_to(croot) and cand2.is_dir():
                return cand2
        return None

    def _resolve_diff_images(qs: dict[str, list[str]]) -> tuple[Path, Path]:
        base_dir = _resolve_run((qs.get("base_build") or [""])[0], (qs.get("base_run") or [""])[0])
        head_dir = _resolve_run((qs.get("head_build") or [""])[0], (qs.get("head_run") or [""])[0])
        if base_dir is None or head_dir is None:
            raise ValueError("invalid base or head run")
        bf = (qs.get("base_file") or [""])[0]
        hf = (qs.get("head_file") or [""])[0]
        if bf:
            bp = (base_dir / bf).resolve()
            if not bp.is_relative_to(base_dir) or not bp.is_file():
                raise PermissionError("base_file outside run directory")
        else:
            b_shots = visual_gate.find_run_screenshots(base_dir)
            if not b_shots:
                raise FileNotFoundError("no screenshots in base run")
            bp = b_shots[-1]
        if hf:
            hp = (head_dir / hf).resolve()
            if not hp.is_relative_to(head_dir) or not hp.is_file():
                raise PermissionError("head_file outside run directory")
        else:
            h_shots = visual_gate.find_run_screenshots(head_dir)
            if not h_shots:
                raise FileNotFoundError("no screenshots in head run")
            by_name = {p.name.lower(): p for p in h_shots}
            hp = by_name.get(bp.name.lower(), h_shots[-1])
        return bp, hp

    def _build_agent_manifest() -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": 1,
            "name": "larp-qa-command-center",
            "domain": "larp_qa",
            "version": __version__,
            "start_with": "/api/agent/snapshot",
            "mcp": {
                "transports": ["stdio"],
                "command": "python -B -m larp_qa.cli mcp",
                "tool_count": len(mcp_server.TOOLS),
            },
            "endpoints": {
                "manifest": "GET /api/agent/manifest",
                "snapshot": "GET /api/agent/snapshot",
                "health": "GET /api/health",
                "compare": "GET /api/compare",
                "copy_lint": "POST /api/copy-lint",
                "pr_watch": "GET /api/pr-watch",
                "pr_watch_refresh": "POST /api/pr-watch/refresh",
                "visual_inbox": "GET /api/visual-inbox",
                "visual_inbox_create": "POST /api/visual-inbox",
                "visual_inbox_annotate": "POST /api/visual-inbox/annotate",
                "visual_inbox_image": "GET /api/visual-inbox/image",
                "visual_gate": "GET /api/visual",
                "passes": "GET /api/passes",
                "events": "GET /api/events",
            },
            "tools": [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t.get("inputSchema") or {},
                }
                for t in mcp_server.TOOLS
            ],
        }

    def _build_agent_snapshot() -> dict[str, Any]:
        builds = collect_builds(root)
        runs = collect_runs(root, rroot, croot)
        pw = pr_watch.load_cached_pr_watch()
        open_inbox = vis_inbox.list_items(status="open", mode="all", limit=100)
        with state_lock:
            copilot_busy = bool(copilot_state["busy"])

        alerts: list[dict[str, Any]] = []
        broken_seals = 0
        for b in builds:
            if not b.get("ok"):
                broken_seals += 1
                alerts.append({
                    "severity": "bad",
                    "source": "seal",
                    "message": f"Seal broken on {b.get('tag') or 'build'}",
                })
        for it in (pw.get("attention") or []):
            reasons_txt = ", ".join(str(r) for r in (it.get("reasons") or []))
            alerts.append({
                "severity": "high" if it.get("priority") == "high" else "warn",
                "source": "pr_watch",
                "message": f"{pw.get('repo') or 'repo'}#{it.get('number')}: {reasons_txt}",
            })
        inbox_open = len(open_inbox)
        if inbox_open > 0:
            alerts.append({
                "severity": "info",
                "source": "visual_inbox",
                "message": f"{inbox_open} open visual inbox item(s)",
            })

        pr_att = int(pw.get("attention_count") or 0)
        needs_attention = broken_seals + pr_att + inbox_open
        active_runs = [
            {
                "build": r.get("build"),
                "run": r.get("run"),
                "verdict": r.get("verdict"),
                "frames": (r.get("presentmon") or {}).get("frames"),
                "fps_mean": (r.get("presentmon") or {}).get("fps_mean"),
                "telemetry_source": (r.get("presentmon") or {}).get("telemetry_source"),
            }
            for r in runs[:15]
        ]
        return {
            "ok": True,
            "status": "ok",
            "service": "larp-qa-command-center",
            "domain": "larp_qa",
            "version": __version__,
            "needs_attention": needs_attention,
            "active_count": len(active_runs),
            "summary": {
                "builds_count": len(builds),
                "broken_seals": broken_seals,
                "runs_count": len(runs),
                "copilot_busy": copilot_busy,
                "pr_attention": pr_att,
                "visual_inbox_open": inbox_open,
            },
            "alerts": alerts,
            "active_runs": active_runs,
            "endpoints": {
                "manifest": "/api/agent/manifest",
                "snapshot": "/api/agent/snapshot",
                "health": "/api/health",
                "copy_lint": "/api/copy-lint",
                "pr_watch": "/api/pr-watch",
                "visual_inbox": "/api/visual-inbox",
            },
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, body: bytes, ctype: str) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, rel_name: str, ctype: str) -> None:
            fp = STATIC_DIR / rel_name
            if not fp.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_bytes(fp.read_bytes(), ctype)

        def _read_json_body(self, max_bytes: int = 65_536) -> dict[str, Any] | None:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > max_bytes:
                return None
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (OSError, json.JSONDecodeError):
                return None

        def do_GET(self) -> None:  # noqa: N802
            if not _is_loopback_host(self.headers.get("Host")):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "loopback Host required"})
                return
            parsed = urlparse(self.path)
            p = parsed.path
            qs = parse_qs(parsed.query)
            if p in ("/", "/index.html"):
                self._send_static("index.html", "text/html; charset=utf-8")
            elif p == "/app.js":
                self._send_static("app.js", "application/javascript; charset=utf-8")
            elif p == "/styles.css":
                self._send_static("styles.css", "text/css; charset=utf-8")
            elif p == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "version": __version__, "mode": "localhost", "builds_dir": root.name})
            elif p == "/api/agent/manifest":
                self._send_json(HTTPStatus.OK, _build_agent_manifest())
            elif p in ("/api/agent/snapshot", "/api/snapshot"):
                self._send_json(HTTPStatus.OK, _build_agent_snapshot())
            elif p == "/api/builds":
                self._send_json(HTTPStatus.OK, {"ok": True, "builds": collect_builds(root)})
            elif p == "/api/runs":
                self._send_json(HTTPStatus.OK, {"ok": True, "runs": collect_runs(root, rroot, croot)})
            elif p == "/api/workers":
                self._send_json(HTTPStatus.OK, workers.load_workers())
            elif p == "/api/pr-watch":
                self._send_json(HTTPStatus.OK, pr_watch.load_cached_pr_watch())
            elif p == "/api/compare":
                bb = (qs.get("base_build") or [""])[0]
                br = (qs.get("base_run") or [""])[0]
                hb = (qs.get("head_build") or [""])[0]
                hr = (qs.get("head_run") or [""])[0]
                raw_to = (qs.get("to_s") or [""])[0].strip()
                raw_auto = (qs.get("auto_3d") or ["0"])[0].strip().lower()
                auto_3d = raw_auto in ("1", "true", "yes", "on")
                try:
                    from_s = float((qs.get("from_s") or ["0"])[0])
                    to_s = float(raw_to) if raw_to else None
                    stale_hours = float((qs.get("stale_hours") or ["2.0"])[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid from_s, to_s, or stale_hours"})
                    return
                if not math.isfinite(from_s) or from_s < 0.0 or not math.isfinite(stale_hours):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "from_s must be finite and >= 0"})
                    return
                if to_s is not None and (not math.isfinite(to_s) or to_s <= from_s):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "to_s must be finite and > from_s"})
                    return
                base_dir = _resolve_run(bb, br)
                head_dir = _resolve_run(hb, hr)
                if base_dir is None or head_dir is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid base or head run"})
                    return
                try:
                    comp = presentmon.compare_runs(
                        base_dir,
                        head_dir,
                        from_s=from_s,
                        to_s=to_s,
                        auto_3d=auto_3d,
                        stale_control_hours=stale_hours,
                    )
                    h_tri = triage.triage_run(head_dir)
                    pose_ok = bisect._load_batch_pose_ok(head_dir)
                    verdict = bisect.evaluate_ab_verdict(comp, head_triage=h_tri, pose_matched=pose_ok)
                    md = presentmon.format_compare_markdown(comp, base_label=base_dir.name, head_label=head_dir.name)
                    self._send_json(HTTPStatus.OK, {"ok": True, "verdict": verdict, "compare": comp, "markdown": md})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff":
                try:
                    stretch = float((qs.get("stretch") or ["1"])[0])
                    bp, hp = _resolve_diff_images(qs)
                    metrics = visual_diff.compute_image_metrics(bp, hp, stretch=stretch)
                    self._send_json(HTTPStatus.OK, {"ok": True, "base_file": bp.name, "head_file": hp.name, "metrics": metrics})
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/raw-image":
                try:
                    side = (qs.get("side") or ["head"])[0].strip().lower()
                    stretch = float((qs.get("stretch") or ["1"])[0])
                    bp, hp = _resolve_diff_images(qs)
                    chosen = bp if side == "base" else hp
                    preview = pass_viewer.decode_buffer_to_png(chosen, cache_dir=croot / ".qa_diff_cache", mode="raw", stretch=stretch)
                    self._send_bytes(preview.read_bytes(), "image/png")
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/shimmer":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                burst = visual_gate.find_shimmer_burst(target)
                if len(burst) < 2:
                    self._send_json(HTTPStatus.OK, {"ok": False, "present": False, "error": "no shimmer burst frames in run"})
                    return
                try:
                    hm_path = (target / "shimmer_heatmap.png").resolve()
                    if not hm_path.is_relative_to(target):
                        raise PermissionError("heatmap path escapes run directory")
                    res = visual_gate.score_shimmer_burst(burst, out_heatmap_png=hm_path)
                    res["heatmap_url"] = f"/api/visual-diff/shimmer-image?build={(qs.get('build') or [''])[0]}&run={(qs.get('run') or [''])[0]}"
                    self._send_json(HTTPStatus.OK, {"ok": True, "present": True, "shimmer": res})
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/shimmer-image":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                hm_path = (target / "shimmer_heatmap.png").resolve()
                if not hm_path.is_relative_to(target):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "heatmap path escapes run directory"})
                    return
                if not hm_path.is_file():
                    burst = visual_gate.find_shimmer_burst(target)
                    if len(burst) < 2:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "shimmer heatmap not found"})
                        return
                    visual_gate.score_shimmer_burst(burst, out_heatmap_png=hm_path)
                self._send_bytes(hm_path.read_bytes(), "image/png")
            elif p == "/api/visual-inbox":
                mode = (qs.get("mode") or ["all"])[0]
                status = (qs.get("status") or ["all"])[0]
                items = vis_inbox.list_items(status=status, mode=mode, limit=200)
                self._send_json(HTTPStatus.OK, {"ok": True, "items": items})
            elif p == "/api/visual-inbox/image":
                fname = (qs.get("file") or [""])[0]
                try:
                    raw_bytes, ctype = vis_inbox.read_media(fname)
                    self._send_bytes(raw_bytes, ctype)
                except visual_sidecar.VisualSidecarError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": exc.message})
            elif p == "/api/visual-diff/image":
                try:
                    zoom = int((qs.get("zoom") or ["4"])[0])
                    stretch = float((qs.get("stretch") or ["1"])[0])
                    crop_size = int((qs.get("crop_size") or ["96"])[0])
                    bp, hp = _resolve_diff_images(qs)
                    cdir = (croot / ".qa_diff_cache").resolve()
                    cdir.mkdir(parents=True, exist_ok=True)
                    key = hashlib.sha256(
                        f"{bp}:{bp.stat().st_mtime_ns}:{hp}:{hp.stat().st_mtime_ns}:{zoom}:{stretch:.2f}:{crop_size}".encode("utf-8")
                    ).hexdigest()[:16]
                    out_png = cdir / f"diff_{key}.png"
                    if not out_png.is_file():
                        visual_diff.render_zoomed_diff_crop(bp, hp, out_png, crop_size=crop_size, zoom=zoom, stretch=stretch)
                    self._send_bytes(out_png.read_bytes(), "image/png")
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/raw-image":
                try:
                    side = (qs.get("side") or ["head"])[0].strip().lower()
                    stretch = float((qs.get("stretch") or ["1"])[0])
                    bp, hp = _resolve_diff_images(qs)
                    chosen = bp if side == "base" else hp
                    preview = pass_viewer.decode_buffer_to_png(chosen, cache_dir=croot / ".qa_diff_cache", mode="raw", stretch=stretch)
                    self._send_bytes(preview.read_bytes(), "image/png")
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/shimmer":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                burst = visual_gate.find_shimmer_burst(target)
                if len(burst) < 2:
                    self._send_json(HTTPStatus.OK, {"ok": False, "present": False, "error": "no shimmer burst frames in run"})
                    return
                try:
                    hm_path = (target / "shimmer_heatmap.png").resolve()
                    if not hm_path.is_relative_to(target):
                        raise PermissionError("heatmap path escapes run directory")
                    res = visual_gate.score_shimmer_burst(burst, out_heatmap_png=hm_path)
                    res["heatmap_url"] = f"/api/visual-diff/shimmer-image?build={(qs.get('build') or [''])[0]}&run={(qs.get('run') or [''])[0]}"
                    self._send_json(HTTPStatus.OK, {"ok": True, "present": True, "shimmer": res})
                except PermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-diff/shimmer-image":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                hm_path = (target / "shimmer_heatmap.png").resolve()
                if not hm_path.is_relative_to(target):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "heatmap path escapes run directory"})
                    return
                if not hm_path.is_file():
                    burst = visual_gate.find_shimmer_burst(target)
                    if len(burst) < 2:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "shimmer heatmap not found"})
                        return
                    visual_gate.score_shimmer_burst(burst, out_heatmap_png=hm_path)
                self._send_bytes(hm_path.read_bytes(), "image/png")
            elif p == "/api/visual-inbox":
                mode = (qs.get("mode") or ["all"])[0]
                status = (qs.get("status") or ["all"])[0]
                items = vis_inbox.list_items(status=status, mode=mode, limit=200)
                self._send_json(HTTPStatus.OK, {"ok": True, "items": items})
            elif p == "/api/visual-inbox/image":
                fname = (qs.get("file") or [""])[0]
                try:
                    raw_bytes, ctype = vis_inbox.read_media(fname)
                    self._send_bytes(raw_bytes, ctype)
                except visual_sidecar.VisualSidecarError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": exc.message})
            elif p == "/api/copilot/status":
                with state_lock:
                    st_copy = dict(copilot_state)
                self._send_json(HTTPStatus.OK, {"ok": True, "status": st_copy})
            elif p == "/api/copilot/pose":
                self._send_json(HTTPStatus.OK, {"ok": True, "pose": copilot.read_bench_pose()})
            elif p == "/api/copilot/waypoints":
                self._send_json(HTTPStatus.OK, copilot.waypoint_list(croot))
            elif p == "/api/fixtures":
                self._send_json(HTTPStatus.OK, copilot.fixture_list(froot))
            elif p == "/api/visual":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "visual": visual_gate.score_run_artifacts(target)})
            elif p == "/api/passes":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                if target is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run"})
                    return
                self._send_json(HTTPStatus.OK, pass_viewer.list_run_passes(target))
            elif p == "/api/image":
                target = _resolve_run((qs.get("build") or [""])[0], (qs.get("run") or [""])[0])
                rel_f = (qs.get("file") or [""])[0]
                if target is None or not rel_f:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid build/run/file"})
                    return
                img_path = (target / rel_f).resolve()
                if not img_path.is_relative_to(target) or not img_path.is_file():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "path outside run directory"})
                    return
                mode = (qs.get("mode") or ["raw"])[0]
                stretch = float((qs.get("stretch") or ["1"])[0])
                try:
                    preview = pass_viewer.decode_buffer_to_png(img_path, cache_dir=target / ".qa_previews", mode=mode, stretch=stretch)
                    self._send_bytes(preview.read_bytes(), "image/png")
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/events":
                with state_lock:
                    busy = bool(copilot_state["busy"])
                payload = json.dumps({
                    "builds": len(collect_builds(root)),
                    "runs": len(collect_runs(root, rroot, croot)),
                    "copilot_busy": busy,
                    "pr_attention": pr_watch.load_cached_pr_watch().get("attention_count", 0),
                })
                body = f"event: snapshot\ndata: {payload}\n\n".encode("utf-8")
                self._send_bytes(body, "text/event-stream; charset=utf-8")
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            if not _is_loopback_host(self.headers.get("Host")) or not _is_same_origin_post(self.headers):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "loopback same-origin POST required"})
                return
            p = urlparse(self.path).path
            max_body = 14 * 1024 * 1024 if p.startswith("/api/visual-inbox") else 65_536
            body = self._read_json_body(max_bytes=max_body)
            if body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid JSON body"})
                return
            if p == "/api/pr-watch/refresh":
                repo = str(body.get("repo") or "larpcity/larp").strip()
                raw_pr = body.get("pr")
                items: list[dict[str, Any]] | None = None
                save_state = True
                if raw_pr is not None:
                    try:
                        if isinstance(raw_pr, bool):
                            raise ValueError("bool")
                        pr_num = int(raw_pr)
                        if pr_num <= 0 or isinstance(raw_pr, float):
                            raise ValueError("range")
                    except (TypeError, ValueError):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "pr must be a positive integer"})
                        return
                    items = [{"kind": "pr", "number": pr_num}]
                    save_state = False
                try:
                    self._send_json(
                        HTTPStatus.OK,
                        pr_watch.check_pr_watch(repo=repo, items=items, save_state=save_state),
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copy-lint":
                text_val = body.get("text")
                if not isinstance(text_val, str):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "text field (string) is required"})
                    return
                profile = str(body.get("profile") or "pr_and_dev").strip() or "pr_and_dev"
                rules_dict = body.get("rules")
                if rules_dict is not None and not isinstance(rules_dict, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "rules must be an object"})
                    return
                rules_path = body.get("rules_path")
                if rules_path is not None and (not isinstance(rules_path, str) or not rules_path.lower().endswith(".json")):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "rules_path must end with .json"})
                    return
                try:
                    res = voice_lint.lint_text(
                        text_val,
                        profile=profile,
                        rules_path=rules_path,
                        rules_dict=rules_dict,
                    )
                    self._send_json(HTTPStatus.OK, res)
                except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/pr-package":
                base_dir = _resolve_run(str(body.get("base_build") or ""), str(body.get("base_run") or ""))
                head_dir = _resolve_run(str(body.get("head_build") or ""), str(body.get("head_run") or ""))
                name = str(body.get("name") or "").strip()
                if base_dir is None or head_dir is None or not name or not copilot._SCENE_RE.match(name):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid base/head run or bundle name"})
                    return
                ev_root = (croot / "pr-evidence").resolve()
                out_dir = (ev_root / name).resolve()
                if not out_dir.is_relative_to(ev_root) or out_dir == ev_root:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bundle path escapes copilot pr-evidence dir"})
                    return
                try:
                    res = visual_diff.package_pr_evidence(
                        base_dir,
                        head_dir,
                        out_dir,
                        title=str(body.get("title") or f"{base_dir.name} vs {head_dir.name}"),
                        zoom=int(body.get("zoom") or 4),
                        stretch=float(body.get("stretch") or 1.0),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/capture":
                scene = str(body.get("scene") or "").strip()
                if not scene or not copilot._SCENE_RE.match(scene):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene name"})
                    return
                out_scene_dir = (croot / scene).resolve()
                if not out_scene_dir.is_relative_to(croot) or out_scene_dir == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "scene path outside copilot_dir"})
                    return
                seconds = float(body.get("seconds") or 15.0)
                frames = int(body.get("frames") or 5)
                stretch = int(body.get("stretch") or 1)
                beep = bool(body.get("beep") or False)
                with state_lock:
                    if copilot_state["busy"]:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "capture already running"})
                        return
                    copilot_state["busy"] = True
                    copilot_state["last_scene"] = scene

                def _worker() -> None:
                    try:
                        res = copilot.copilot_capture(scene, seconds=seconds, frames=frames, out_dir=out_scene_dir, stretch=stretch, beep=beep)
                    except Exception as exc:
                        res = {"ok": False, "error": str(exc)}
                    with state_lock:
                        copilot_state["busy"] = False
                        copilot_state["last_result"] = res

                threading.Thread(target=_worker, daemon=True).start()
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "started": True, "scene": scene})
            elif p == "/api/copilot/waypoints/save":
                name = str(body.get("name") or "").strip()
                try:
                    res = copilot.waypoint_save(
                        name,
                        croot,
                        cam_pos=body.get("cam_pos"),
                        yaw_deg=float(body.get("yaw_deg") or 0.0),
                        pitch_deg=float(body.get("pitch_deg") or 0.0),
                        fov_deg=float(body["fov_deg"]) if body.get("fov_deg") is not None else None,
                        time_of_day=body.get("time_of_day"),
                        fixture=body.get("fixture"),
                        notes=body.get("notes"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/warp":
                name = str(body.get("name") or "").strip()
                sub = str(body.get("scene") or "_live").strip()
                if not sub or not copilot._SCENE_RE.match(sub):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene/target"})
                    return
                target_dir = (croot / sub).resolve()
                if not target_dir.is_relative_to(croot) or target_dir == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "target outside copilot_dir"})
                    return
                try:
                    res = copilot.warp_to_waypoint(
                        name,
                        croot,
                        target_dir,
                        time_of_day=body.get("time_of_day"),
                        freeze_time=body.get("freeze_time"),
                        weather=body.get("weather"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/live-ctrl":
                settings = body.get("settings")
                sub = str(body.get("scene") or "_live").strip()
                if not sub or not copilot._SCENE_RE.match(sub):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene/target"})
                    return
                target_dir = (croot / sub).resolve()
                if not target_dir.is_relative_to(croot) or target_dir == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "target outside copilot_dir"})
                    return
                try:
                    res = copilot.write_live_ctrl(target_dir, settings)
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/passes-now":
                sub = str(body.get("scene") or "_live").strip()
                if not sub or not copilot._SCENE_RE.match(sub):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene/target"})
                    return
                target_cap = (croot / sub).resolve()
                if not target_cap.is_relative_to(croot) or target_cap == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "capture dir outside copilot_dir"})
                    return
                try:
                    res = copilot.trigger_passes_now(target_cap)
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/bench-mod":
                sub = str(body.get("scene") or "_live").strip()
                if not sub or not copilot._SCENE_RE.match(sub):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene/target"})
                    return
                target_dir = (croot / sub).resolve()
                if not target_dir.is_relative_to(croot) or target_dir == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "target outside copilot_dir"})
                    return
                try:
                    res = copilot.write_bench_mod_ini(
                        target_dir,
                        teleport=body.get("teleport"),
                        time_of_day=body.get("time_of_day"),
                        freeze_time=body.get("freeze_time"),
                        weather=body.get("weather"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/copilot/batch-4scene":
                prefix = str(body.get("scene_prefix") or body.get("scene") or "").strip()
                if not prefix or not copilot._SCENE_RE.match(prefix):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid scene_prefix"})
                    return
                target_dir = (croot / prefix).resolve()
                if not target_dir.is_relative_to(croot) or target_dir == croot:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "scene_prefix outside copilot_dir"})
                    return
                try:
                    settle_s = float(body.get("settle_s", 15.0))
                    capture_s = float(body.get("capture_s", 15.0))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid settle_s or capture_s"})
                    return
                if not (1.0 <= settle_s <= 120.0) or not (3.0 <= capture_s <= 120.0):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "settle_s/capture_s out of bounds"})
                    return
                idle_orbit_guard = bool(body.get("idle_orbit_guard", True))
                raw_data_dir = str(body.get("data_dir") or "").strip()
                if raw_data_dir:
                    batch_data_dir = Path(raw_data_dir).resolve()
                    if not batch_data_dir.is_dir():
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "data_dir does not exist"})
                        return
                else:
                    batch_data_dir = target_dir
                with state_lock:
                    if copilot_state["busy"]:
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "copilot worker already running"})
                        return
                    copilot_state["busy"] = True
                    copilot_state["last_scene"] = prefix
                    copilot_state["batch_progress"] = {
                        "scene_index": 0,
                        "scene_count": len(copilot.DEFAULT_4_SCENES),
                        "scene_name": "",
                        "phase": "starting",
                        "pose_matched": None,
                        "orbit_detected": False,
                    }

                def _on_progress(prog: dict[str, Any]) -> None:
                    with state_lock:
                        copilot_state["batch_progress"] = dict(prog)

                def _batch_worker() -> None:
                    try:
                        res = copilot.run_tier2_4scene_batch(
                            prefix,
                            batch_data_dir,
                            croot,
                            settle_s=settle_s,
                            capture_s=capture_s,
                            idle_orbit_guard=idle_orbit_guard,
                            progress_cb=_on_progress,
                        )
                    except Exception as exc:
                        res = {"ok": False, "error": str(exc)}
                    with state_lock:
                        copilot_state["busy"] = False
                        copilot_state["last_result"] = res

                threading.Thread(target=_batch_worker, daemon=True).start()
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "started": True, "scene_prefix": prefix})
            elif p == "/api/fixtures/snapshot":
                name = str(body.get("name") or "").strip()
                data_dir = str(body.get("data_dir") or "").strip()
                commit_sha = body.get("commit_sha")
                try:
                    res = copilot.fixture_snapshot(name, data_dir, fixtures_root=froot, commit_sha=commit_sha)
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            elif p == "/api/visual-inbox":
                try:
                    item = vis_inbox.create_item(
                        data_url=body.get("dataUrl") or body.get("data_url"),
                        annotated_data_url=body.get("annotatedDataUrl") or body.get("annotated_data_url"),
                        shimmer_heatmap_data_url=body.get("shimmerHeatmapDataUrl") or body.get("shimmer_heatmap_data_url"),
                        artifact_d_shimmer=body.get("artifact_d_shimmer") if isinstance(body.get("artifact_d_shimmer"), dict) else None,
                        mode=str(body.get("mode") or "live"),
                        title=str(body.get("title") or ""),
                        note=str(body.get("note") or ""),
                        tags=body.get("tags"),
                        markup_data=body.get("markup_data") if "markup_data" in body else body.get("markupData"),
                        provenance=body.get("provenance") if isinstance(body.get("provenance"), dict) else {},
                        capture_backend=str(body.get("capture_backend") or "web"),
                        capture_ms=body.get("capture_ms"),
                        hotkey=str(body.get("hotkey") or ""),
                        silent=body.get("silent"),
                    )
                    self._send_json(HTTPStatus.CREATED, {"ok": True, "item": item})
                except visual_sidecar.VisualSidecarError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": exc.message})
            elif p == "/api/visual-inbox/annotate":
                try:
                    item = vis_inbox.update_item(
                        str(body.get("id") or ""),
                        status=body.get("status"),
                        note=body.get("note"),
                        tags=body.get("tags"),
                        markup_data=body.get("markup_data") if "markup_data" in body else body.get("markupData"),
                        annotated_data_url=body.get("annotatedDataUrl") or body.get("annotated_data_url"),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "item": item})
                except visual_sidecar.VisualSidecarError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": exc.message})
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, int(port)), Handler)


def serve(
    builds_dir: str | Path,
    *,
    runs_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
    copilot_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    srv = make_server(builds_dir, runs_dir=runs_dir, fixtures_dir=fixtures_dir, copilot_dir=copilot_dir, host=host, port=port)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
