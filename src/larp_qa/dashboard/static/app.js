"use strict";

const tabs = document.querySelectorAll(".tab");
const panels = document.querySelectorAll(".panel");
function switchTab(tabName) {
  tabs.forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  panels.forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
}
for (const btn of tabs) {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
}

let allRuns = [];
let allBuilds = [];
let currentPasses = [];
let lastVisualResult = null;
let lastComparePayload = null;
let lastPrWatch = null;

function show(val) {
  if (val === null || val === undefined || val === "") return "--";
  if (typeof val === "boolean") return val ? "yes" : "no";
  return String(val);
}

function el(tag, attrs = null, children = null) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") node.className = String(v);
      else if (k === "textContent") node.textContent = show(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v === true) node.setAttribute(k, "");
      else node.setAttribute(k, String(v));
    }
  }
  const add = (c) => {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) c.forEach(add);
    else if (c instanceof Node) node.appendChild(c);
    else node.appendChild(document.createTextNode(show(c)));
  };
  add(children);
  return node;
}

function badge(text, kind = "plain") {
  return el("span", { className: kind === "plain" ? "badge" : `badge badge-${kind}`, textContent: text });
}

function dataTable(headers, rows, emptyText = "No records.") {
  if (!rows || !rows.length) return el("div", { className: "muted", textContent: emptyText });
  const wrap = el("div", { className: "table-wrap" });
  const tbl = el("table", { className: "cmp-tbl" });
  const htr = el("tr", null, headers.map((h) => el("th", { className: h.num ? "num" : "", textContent: h.label ?? h })));
  tbl.appendChild(el("thead", null, htr));
  const tbody = el("tbody");
  for (const r of rows) {
    const tr = el("tr");
    r.forEach((cell, idx) => {
      const isNum = Boolean(headers[idx]?.num);
      const td = el("td", { className: isNum ? "num" : "" });
      if (cell instanceof Node) td.appendChild(cell);
      else td.textContent = show(cell);
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  }
  tbl.appendChild(tbody);
  wrap.appendChild(tbl);
  return wrap;
}

function setHost(id, node) {
  const host = document.getElementById(id);
  if (!host) return;
  host.innerHTML = "";
  host.appendChild(node);
}

function parseRunVal(val) {
  const idx = (val || "").indexOf("::");
  if (idx < 0) return { build: "", run: "" };
  return { build: val.slice(0, idx), run: val.slice(idx + 2) };
}

function populateRunSelect(sel, runs) {
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = "";
  for (const r of runs) {
    const opt = document.createElement("option");
    opt.value = `${r.build}::${r.run}`;
    const fps = r.presentmon?.fps_mean != null ? ` (${r.presentmon.fps_mean} fps)` : "";
    opt.textContent = `${r.build} / ${r.run}${fps}`;
    sel.appendChild(opt);
  }
  if (prev && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

function fmtSigned(v, unit = "", digits = 2) {
  if (v === null || v === undefined) return "n/a";
  const num = Number(v);
  return `${num >= 0 ? "+" : ""}${num.toFixed(digits)}${unit}`;
}

function renderBuilds(builds) {
  const cnt = document.getElementById("builds-count");
  if (cnt) cnt.textContent = String(builds.length);
  const okCount = builds.filter((b) => b.ok).length;
  document.getElementById("kpi-builds-val").textContent = `${okCount} / ${builds.length}`;
  document.getElementById("kpi-builds-sub").textContent = builds[0] ? `Latest: ${builds[0].tag}` : "No sealed builds";

  const rows = builds.map((b) => [
    b.tag,
    (b.commit_sha || "--").slice(0, 10),
    badge(b.ok ? "SEALED" : "BROKEN", b.ok ? "ok" : "bad"),
    `${b.mimalloc_policy || "allow"} (${b.mi_malloc_imports ?? 0})`,
    b.shader_replace_count ?? 0,
  ]);
  setHost("builds-table", dataTable(
    [{ label: "Tag" }, { label: "Commit" }, { label: "Seal" }, { label: "mimalloc" }, { label: "DXILs", num: true }],
    rows,
    "No larp-seal.json builds discovered.",
  ));
}

function renderRunsTable(runs) {
  document.getElementById("kpi-runs-val").textContent = String(runs.length);
  const pmCount = runs.filter((r) => r.presentmon?.frames > 0).length;
  document.getElementById("kpi-runs-sub").textContent = `${pmCount} with PresentMon telemetry`;

  const rows = runs.map((r) => {
    const pm = r.presentmon || {};
    const pl = r.play_log || {};
    const f3 = pl.frame_3d || {};
    const mem = pl.memory || {};
    return [
      `${r.build} / ${r.run}`,
      badge(r.verdict, r.verdict === "PASS" ? "ok" : "bad"),
      pm.fps_mean ?? "n/a",
      pm.ft_p99_ms != null ? `${pm.ft_p99_ms} ms` : "n/a",
      f3.prep_3d_med_ms != null ? `${f3.prep_3d_med_ms} ms` : "n/a",
      pm.non_prep_cpu_ms != null ? `${pm.non_prep_cpu_ms} ms` : "n/a",
      mem.shared_max_mb != null ? `${mem.shared_max_mb} MB` : "n/a",
      mem.card_max_mb != null ? `${mem.card_max_mb} MB` : "n/a",
    ];
  });
  setHost("runs-table", dataTable(
    [
      { label: "Run" }, { label: "Verdict" }, { label: "FPS", num: true },
      { label: "p99", num: true }, { label: "Prep 3D", num: true },
      { label: "Non-Prep CPU", num: true }, { label: "Shared Max", num: true }, { label: "VRAM Max", num: true },
    ],
    rows,
    "No runs discovered.",
  ));
}

function renderPrWatch(pw) {
  lastPrWatch = pw || {};
  const att = Number(pw?.attention_count || 0);
  const total = Number(pw?.total || 0);
  document.getElementById("kpi-pr-val").textContent = att > 0 ? `${att} NEED REPLY` : `${total} clean`;
  document.getElementById("kpi-pr-sub").textContent = pw?.repo ? `${pw.repo} (${pw.checked_utc || "cached"})` : "Click Check PRs";

  const rows = (pw?.items || []).map((it) => [
    el("a", { href: it.url || "#", target: "_blank", rel: "noopener", textContent: `#${it.number} (${it.kind})` }),
    it.title.slice(0, 48),
    badge(it.state || "--", it.state === "OPEN" ? "sky" : "plain"),
    badge(it.priority || "low", it.priority === "high" ? "bad" : it.priority === "medium" ? "warn" : "ok"),
    (it.reasons || []).join(", ") || "up-to-date",
  ]);
  setHost("pr-watch-table", dataTable(
    [{ label: "PR/Issue" }, { label: "Title" }, { label: "State" }, { label: "Priority" }, { label: "Status" }],
    rows,
    "No PR Watch cache yet. Click Check PRs.",
  ));
}

function renderWorkers(data) {
  const rows = (data?.workers || []).map((w) => [
    w.name,
    badge(w.kind, w.kind === "local_gpu" ? "sky" : "plain"),
    w.adapter || w.ssh_host || "--",
    (w.capabilities || []).join(", ") || "--",
    badge(w.allow_game_run ? "game-ok" : "cpu-only", w.allow_game_run ? "ok" : "warn"),
  ]);
  setHost("workers-table", dataTable(
    [{ label: "Name" }, { label: "Kind" }, { label: "Target" }, { label: "Capabilities" }, { label: "Role" }],
    rows,
    "No external ~/.config/larp-qa/workers.json configured (clean-room defaults active).",
  ));
}

function renderAttention(builds, compPayload, prWatch, pose) {
  const alerts = [];
  for (const b of builds || []) {
    if (!b.ok) alerts.push(["bad", `Seal broken on build ${b.tag}: ${(b.errors || []).join("; ")}`]);
  }
  for (const it of (prWatch?.attention || [])) {
    alerts.push([it.priority === "high" ? "bad" : "warn", `PR Watch ${prWatch.repo}#${it.number}: ${(it.reasons || []).join(", ")} — ${it.title}`]);
  }
  const flags = compPayload?.compare?.play_log?.flags || [];
  for (const fl of flags) {
    alerts.push([fl.severity === "high" ? "bad" : "warn", `${fl.code}: ${fl.detail}`]);
  }
  if (compPayload?.verdict?.hold) {
    alerts.push(["bad", `Compare Verdict HOLD: ${(compPayload.verdict.reasons || []).join("; ")}`]);
  }
  for (const w of compPayload?.compare?.warnings || []) {
    alerts.push(["warn", `${w.code}: ${w.detail}`]);
  }
  if (pose?.attached && pose?.orbit_detected) {
    alerts.push(["warn", "BenchCtrlV2 idle orbit camera detected!"]);
  }

  document.getElementById("attention-summary").textContent = alerts.length ? `${alerts.length} alert(s)` : "all clean";
  const ul = document.getElementById("attention-list");
  ul.innerHTML = "";
  if (!alerts.length) {
    ul.appendChild(el("li", { className: "attention-item" }, [badge("OK", "ok"), "Zero seal, regression, or PR Watch blockers."]));
  } else {
    for (const [kind, text] of alerts) {
      ul.appendChild(el("li", { className: "attention-item" }, [badge(kind.toUpperCase(), kind), text]));
    }
  }
}

function renderCompareTables(payload, baseLabel, headLabel) {
  lastComparePayload = payload;
  const comp = payload.compare;
  const verdict = payload.verdict || { verdict: "--", hold: false, reasons: [] };
  const b = comp.base, h = comp.head, d = comp.delta;

  const vBadge = document.getElementById("verdict-badge");
  if (vBadge) {
    vBadge.textContent = verdict.verdict;
    vBadge.className = `badge badge-${verdict.verdict === "KEEP" ? "ok" : verdict.verdict === "HOLD" ? "bad" : "warn"}`;
  }
  document.getElementById("kpi-cmp-val").textContent = `${verdict.verdict} (${fmtSigned(d.fps_mean, " fps")})`;
  document.getElementById("kpi-cmp-sub").textContent = `${baseLabel} -> ${headLabel}`;

  const pmRows = [
    ["FPS mean", "fps_mean", ""],
    ["1% low FPS", "fps_1pct_low", ""],
    ["0.1% low FPS", "fps_0_1pct_low", ""],
    ["FrameTime p50", "ft_p50_ms", " ms"],
    ["FrameTime p99", "ft_p99_ms", " ms"],
    ["FrameTime p999", "ft_p999_ms", " ms"],
    ["FrameTime max", "ft_max_ms", " ms"],
    ["CPUBusy med", "cpu_busy_med_ms", " ms"],
    ["GPUBusy med", "gpu_busy_med_ms", " ms"],
    ["Stalls >150ms/min", "stalls_150_per_min", ""],
    ["Stalls >250ms/min", "stalls_250_per_min", ""],
  ].map(([label, key, unit]) => [
    label,
    b[key] != null ? `${b[key]}${unit}` : "n/a",
    h[key] != null ? `${h[key]}${unit}` : "n/a",
    fmtSigned(d[key], unit),
  ]);
  setHost("cmp-table", dataTable(
    [{ label: "Metric" }, { label: baseLabel, num: true }, { label: headLabel, num: true }, { label: "Delta", num: true }],
    pmRows,
  ));

  const badges = document.getElementById("p99-badges");
  if (badges) {
    badges.innerHTML = "";
    const badgeList = [
      [`FPS: ${b.fps_mean ?? "n/a"} -> ${h.fps_mean ?? "n/a"}`, "sky"],
      [`p99: ${b.ft_p99_ms ?? "n/a"} -> ${h.ft_p99_ms ?? "n/a"} ms`, "plain"],
      [`CPUBusy: ${fmtSigned(d.cpu_busy_med_ms, " ms")}`, (d.cpu_busy_med_ms ?? 0) > 1.5 ? "bad" : "ok"],
      [`GPUBusy: ${fmtSigned(d.gpu_busy_med_ms, " ms")}`, (d.gpu_busy_med_ms ?? 0) > 1.5 ? "bad" : "ok"],
    ];
    for (const w of comp?.warnings || []) {
      const wDetail = w.split_s != null ? `${w.code} (split=${w.split_s}s)` : `${w.code}${w.age_hours != null ? ` (${w.age_hours}h)` : ""}`;
      badgeList.push([wDetail, "warn"]);
    }
    const win = comp?.window || {};
    if (win.auto_3d_applied) {
      badgeList.push([`Auto 3D: base=${win.base_from_s ?? 0}s head=${win.head_from_s ?? 0}s`, "ok"]);
    } else if ((win.from_s ?? 0) > 0 || win.to_s != null) {
      badgeList.push([`Window: ${win.from_s ?? 0}s..${win.to_s != null ? `${win.to_s}s` : "end"}`, "sky"]);
    }
    if (b.telemetry_source === "mangohud" || h.telemetry_source === "mangohud") {
      badgeList.push(["MangoHud", "sky"]);
    }
    const epFb = comp?.play_log?.diagnostics?.head?.epoch_mismatch_fallbacks;
    if (epFb != null && epFb > 0) {
      badgeList.push([`EpochFallback: ${epFb}`, "warn"]);
    }
    for (const [txt, k] of badgeList) {
      badges.appendChild(badge(txt, k));
    }
  }

  const pl = comp.play_log || {};
  const dec = pl.decomposition || {};
  const bf = pl.base?.frame_3d || {}, hf = pl.head?.frame_3d || {};
  const bm = pl.base?.memory || {}, hm = pl.head?.memory || {};
  const bp = pl.base?.pipelines || {}, hp = pl.head?.pipelines || {};
  const pd = pl.delta || {};
  document.getElementById("kpi-mem-val").textContent =
    `${fmtSigned(pd.prep_3d_med_ms, "ms")} / ${fmtSigned(dec.delta_non_prep_cpu_ms, "ms")} / ${fmtSigned(pd.shared_max_mb, "MB", 0)}`;
  document.getElementById("kpi-mem-sub").textContent = "Prep / Non-Prep CPU / Shared Max delta";

  const logRows = (pl.base_present || pl.head_present) ? [
    ["prep_3d_med (preparing)", bf.prep_3d_med_ms != null ? `${bf.prep_3d_med_ms} ms` : "n/a", hf.prep_3d_med_ms != null ? `${hf.prep_3d_med_ms} ms` : "n/a", fmtSigned(pd.prep_3d_med_ms, " ms")],
    ["non_prep_cpu (CPUBusy - prep)", dec.base_non_prep_cpu_ms != null ? `${dec.base_non_prep_cpu_ms} ms` : "n/a", dec.head_non_prep_cpu_ms != null ? `${dec.head_non_prep_cpu_ms} ms` : "n/a", fmtSigned(dec.delta_non_prep_cpu_ms, " ms")],
    ["gpu_wait_3d_med", bf.gpu_wait_3d_med_ms != null ? `${bf.gpu_wait_3d_med_ms} ms` : "n/a", hf.gpu_wait_3d_med_ms != null ? `${hf.gpu_wait_3d_med_ms} ms` : "n/a", fmtSigned(pd.gpu_wait_3d_med_ms, " ms")],
    ["Shared GPU MB (3D med)", bm.shared_3d_med_mb != null ? `${bm.shared_3d_med_mb} MB` : "n/a", hm.shared_3d_med_mb != null ? `${hm.shared_3d_med_mb} MB` : "n/a", fmtSigned(pd.shared_3d_med_mb, " MB", 1)],
    ["Shared GPU MB (max)", bm.shared_max_mb != null ? `${bm.shared_max_mb} MB` : "n/a", hm.shared_max_mb != null ? `${hm.shared_max_mb} MB` : "n/a", fmtSigned(pd.shared_max_mb, " MB", 1)],
    ["Card VRAM MB (max)", bm.card_max_mb != null ? `${bm.card_max_mb} MB` : "n/a", hm.card_max_mb != null ? `${hm.card_max_mb} MB` : "n/a", fmtSigned(pd.card_max_mb, " MB", 1)],
    ["Process Private RAM (max)", bm.process_max_mb != null ? `${bm.process_max_mb} MB` : "n/a", hm.process_max_mb != null ? `${hm.process_max_mb} MB` : "n/a", fmtSigned(pd.process_max_mb, " MB", 1)],
    ["Objects waiting (max)", bm.objects_waiting_max ?? "n/a", hm.objects_waiting_max ?? "n/a", fmtSigned(pd.objects_waiting_max, "", 0)],
    ["created_without_blob", bp.created_without_blob ?? "n/a", hp.created_without_blob ?? "n/a", fmtSigned(pd.created_without_blob, "", 0)],
    ["shader_cache_misses", bp.shader_cache_misses ?? "n/a", hp.shader_cache_misses ?? "n/a", fmtSigned(pd.shader_cache_misses, "", 0)],
  ] : [];
  setHost("cmp-log-table", dataTable(
    [{ label: "play.log Metric" }, { label: baseLabel, num: true }, { label: headLabel, num: true }, { label: "Delta", num: true }],
    logRows,
    "No play.log present in compared runs.",
  ));

  const mh = comp.mangohud || {};
  const bmh = mh.base || {}, hmh = mh.head || {}, dmh = mh.delta || {};
  const mhSpecs = [
    ["GPU Load med", "gpu_load_med_pct", "%", 1],
    ["CPU Load med", "cpu_load_med_pct", "%", 1],
    ["VRAM Used med", "vram_used_mb_med", " MB", 1],
    ["VRAM Used max", "vram_used_mb_max", " MB", 1],
    ["System RAM med", "ram_used_mb_med", " MB", 1],
    ["System RAM max", "ram_used_mb_max", " MB", 1],
    ["GPU Temp med", "gpu_temp_med_c", " C", 1],
    ["GPU Power med", "gpu_power_med_w", " W", 1],
  ];
  const hasMh = Boolean((mh.base_present || mh.head_present) && mhSpecs.some(([, k]) => bmh[k] != null || hmh[k] != null));
  const mhCard = document.getElementById("cmp-mh-card");
  if (mhCard) mhCard.hidden = !hasMh;
  const mhRows = hasMh ? mhSpecs.map(([label, key, unit, digits]) => [
    label,
    bmh[key] != null ? `${bmh[key]}${unit}` : "n/a",
    hmh[key] != null ? `${hmh[key]}${unit}` : "n/a",
    fmtSigned(dmh[key], unit, digits),
  ]) : [];
  setHost("cmp-mh-table", dataTable(
    [{ label: "MangoHud Metric" }, { label: baseLabel, num: true }, { label: headLabel, num: true }, { label: "Delta", num: true }],
    mhRows,
    "No MangoHud VRAM/load columns in compared runs.",
  ));

  const scRows = Object.entries(comp.scenes || {}).map(([sname, sc]) => [
    sname,
    `${sc.base.fps_mean} -> ${sc.head.fps_mean} (${fmtSigned(sc.delta.fps_mean)})`,
    `${sc.base.ft_p99_ms} -> ${sc.head.ft_p99_ms} ms`,
    `${sc.base.cpu_busy_med_ms} -> ${sc.head.cpu_busy_med_ms} ms`,
    `${sc.base.gpu_busy_med_ms} -> ${sc.head.gpu_busy_med_ms} ms`,
  ]);
  setHost("cmp-scenes-table", dataTable(
    [{ label: "Scene" }, { label: "FPS", num: true }, { label: "p99", num: true }, { label: "CPUBusy", num: true }, { label: "GPUBusy", num: true }],
    scRows,
    "Single-CSV comparison (no multi-scene batch CSVs).",
  ));
}

async function runCompare() {
  const b = parseRunVal(document.getElementById("cmp-base")?.value);
  const h = parseRunVal(document.getElementById("cmp-head")?.value);
  if (!b.run || !h.run) return;
  const q = new URLSearchParams({ base_build: b.build, base_run: b.run, head_build: h.build, head_run: h.run });
  const fromStr = document.getElementById("cmp-from-s")?.value.trim();
  const toStr = document.getElementById("cmp-to-s")?.value.trim();
  if (fromStr) q.set("from_s", fromStr);
  if (toStr) q.set("to_s", toStr);
  if (document.getElementById("cmp-auto-3d")?.checked) q.set("auto_3d", "1");
  const res = await fetch(`/api/compare?${q}`);
  const data = await res.json();
  if (!data.ok) {
    document.getElementById("cmp-md").textContent = `Compare error: ${data.error || "unknown"}`;
    return;
  }
  renderCompareTables(data, b.run, h.run);
  document.getElementById("cmp-md").textContent = data.markdown;
  renderAttention(allBuilds, lastComparePayload, lastPrWatch, null);
}

function renderVisualThumbs() {
  const host = document.getElementById("vis-thumbs");
  if (!host || !lastVisualResult) return;
  const { build, run, visual } = lastVisualResult;
  const stretch = document.getElementById("visual-stretch10x")?.checked ? "10" : "1";
  host.innerHTML = "";
  for (const im of (visual.images || [])) {
    const q = new URLSearchParams({ build, run, file: `captures/${im.name}`, mode: "raw", stretch });
    host.appendChild(el("figure", null, [
      el("img", { src: `/api/image?${q}`, alt: im.name }),
      el("figcaption", { textContent: `${im.name} (${stretch}x) | C=${im.artifact_c_speckles?.per_mp_ge20}/MP | A=${im.artifact_a_shadow_blocks?.strict_black_tiles}` }),
    ]));
  }
}

async function runVisualGate() {
  const { build, run } = parseRunVal(document.getElementById("vis-run")?.value);
  if (!run) return;
  const res = await fetch(`/api/visual?${new URLSearchParams({ build, run })}`);
  const data = await res.json();
  document.getElementById("visual-out").textContent = JSON.stringify(data, null, 2);
  if (data.ok && data.visual) {
    lastVisualResult = { build, run, visual: data.visual };
    renderVisualThumbs();
  }
}

async function runVisualDiff() {
  const b = parseRunVal(document.getElementById("vdiff-base")?.value);
  const h = parseRunVal(document.getElementById("vdiff-head")?.value);
  const stretch = document.getElementById("vdiff-stretch")?.value || "1";
  if (!b.run || !h.run) return;
  const q = new URLSearchParams({ base_build: b.build, base_run: b.run, head_build: h.build, head_run: h.run, stretch, zoom: "4" });
  const res = await fetch(`/api/visual-diff?${q}`);
  const data = await res.json();
  const host = document.getElementById("vdiff-badges");
  if (host) {
    host.innerHTML = "";
    if (!data.ok) {
      host.appendChild(badge(data.error || "no paired screenshots", "warn"));
    } else {
      const m = data.metrics;
      host.appendChild(badge(`SSIM ${m.ssim}`, m.ssim >= 0.98 ? "ok" : "warn"));
      host.appendChild(badge(`PSNR ${m.psnr_db} dB`, "sky"));
      host.appendChild(badge(`MAE ${m.mae}`, "plain"));
      host.appendChild(badge(`Changed >2: ${m.pct_changed_gt2}%`, "plain"));
      document.getElementById("vdiff-img").src = `/api/visual-diff/image?${q}`;
    }
  }
}

function updatePassImages() {
  const { build, run } = parseRunVal(document.getElementById("pass-run")?.value);
  const file = document.getElementById("pass-file")?.value || "";
  const mode = document.getElementById("pass-mode")?.value || "raw";
  const stretch = document.getElementById("pass-stretch")?.value || "1";
  const pix = Boolean(document.getElementById("pass-pixelated")?.checked ?? true);
  const stretchVal = document.getElementById("pass-stretch-val");
  if (stretchVal) stretchVal.textContent = `${stretch}x`;
  if (!run || !file) return;
  const rawPass = currentPasses.find((p) => p.file.toLowerCase().endsWith(".png")) || { file };
  const rawImg = document.getElementById("pass-img-raw");
  const bufImg = document.getElementById("pass-img-buf");
  if (rawImg) {
    rawImg.classList.toggle("pixelated", pix);
    rawImg.src = `/api/image?${new URLSearchParams({ build, run, file: rawPass.file, mode: "raw", stretch: "1" })}`;
  }
  if (bufImg) {
    bufImg.classList.toggle("pixelated", pix);
    bufImg.src = `/api/image?${new URLSearchParams({ build, run, file, mode, stretch })}`;
  }
}

async function loadPassesForRun() {
  const { build, run } = parseRunVal(document.getElementById("pass-run")?.value);
  if (!run) return;
  const res = await fetch(`/api/passes?${new URLSearchParams({ build, run })}`);
  const data = await res.json();
  currentPasses = data.passes || [];
  const sel = document.getElementById("pass-file");
  if (sel) {
    sel.innerHTML = "";
    for (const p of currentPasses) {
      const opt = document.createElement("option");
      opt.value = p.file;
      opt.textContent = `${p.name} [${p.dxgi_format || "bin"}]`;
      sel.appendChild(opt);
    }
    const nonPng = currentPasses.find((p) => !p.file.toLowerCase().endsWith(".png"));
    if (nonPng) {
      sel.value = nonPng.file;
      const modeSel = document.getElementById("pass-mode");
      if (modeSel && nonPng.default_mode) modeSel.value = nonPng.default_mode;
    }
  }
  document.getElementById("passes-meta").textContent = JSON.stringify(currentPasses, null, 2);
  setHost("passes-table", dataTable(
    [{ label: "Name" }, { label: "File" }, { label: "Format" }, { label: "Shader Hash" }, { label: "Mode" }],
    currentPasses.map((p) => [p.name, p.file, p.dxgi_format || "--", p.shader_hash || "--", p.default_mode || "raw"]),
    "No pass buffers found.",
  ));
  updatePassImages();
}

const presetSel = document.getElementById("cp-preset");
const presetEnv = document.getElementById("cp-preset-env");
const syncPreset = () => { if (presetEnv && presetSel) presetEnv.textContent = presetSel.value; };
presetSel?.addEventListener("change", syncPreset);
syncPreset();

document.getElementById("refresh-all-btn")?.addEventListener("click", refreshAll);
document.getElementById("cmp-btn")?.addEventListener("click", runCompare);
document.getElementById("copy-md-btn")?.addEventListener("click", async () => {
  const txt = document.getElementById("cmp-md")?.textContent || "";
  if (navigator.clipboard && txt) await navigator.clipboard.writeText(txt);
});
document.getElementById("pkg-pr-btn")?.addEventListener("click", async () => {
  const b = parseRunVal(document.getElementById("cmp-base")?.value);
  const h = parseRunVal(document.getElementById("cmp-head")?.value);
  if (!b.run || !h.run) return;
  const name = `${b.run}_vs_${h.run}`.replace(/[^A-Za-z0-9_.\-]/g, "_").slice(0, 64);
  const res = await fetch("/api/pr-package", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ base_build: b.build, base_run: b.run, head_build: h.build, head_run: h.run, name }),
  });
  const data = await res.json();
  document.getElementById("cmp-md").textContent = data.ok ? `Exported PR bundle to: ${data.out_dir}\n\n` + (document.getElementById("cmp-md").textContent || "") : `Export failed: ${data.error}`;
});
document.getElementById("pr-refresh-btn")?.addEventListener("click", async () => {
  const repo = document.getElementById("pr-repo")?.value.trim() || "larpcity/larp";
  const res = await fetch("/api/pr-watch/refresh", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repo }),
  });
  const data = await res.json();
  renderPrWatch(data);
  renderAttention(allBuilds, lastComparePayload, data, null);
});
document.getElementById("vis-run-btn")?.addEventListener("click", runVisualGate);
document.getElementById("visual-stretch10x")?.addEventListener("change", renderVisualThumbs);
document.getElementById("vdiff-btn")?.addEventListener("click", runVisualDiff);
document.getElementById("pass-run")?.addEventListener("change", loadPassesForRun);
document.getElementById("pass-file")?.addEventListener("change", () => {
  const sel = document.getElementById("pass-file")?.value;
  const hit = currentPasses.find((p) => p.file === sel);
  if (hit && hit.default_mode) {
    const modeSel = document.getElementById("pass-mode");
    if (modeSel) modeSel.value = hit.default_mode;
  }
  updatePassImages();
});
document.getElementById("pass-mode")?.addEventListener("change", updatePassImages);
document.getElementById("pass-stretch")?.addEventListener("input", updatePassImages);
document.getElementById("pass-pixelated")?.addEventListener("change", updatePassImages);
document.getElementById("pass-refresh-btn")?.addEventListener("click", refreshAll);

async function refreshCopilot() {
  const [cRes, fRes, wRes, pRes] = await Promise.all([
    fetch("/api/copilot/status"),
    fetch("/api/fixtures"),
    fetch("/api/copilot/waypoints"),
    fetch("/api/copilot/pose"),
  ]);
  const [cJson, fJson, wJson, pJson] = await Promise.all([cRes.json(), fRes.json(), wRes.json(), pRes.json()]);
  const pose = pJson.pose || { attached: false };
  document.getElementById("copilot-out").textContent = JSON.stringify({ status: cJson.status, pose, waypoints: wJson, fixtures: fJson }, null, 2);

  setHost("waypoints-table", dataTable(
    [{ label: "Name" }, { label: "Position" }, { label: "Yaw", num: true }, { label: "ToD" }],
    (wJson.waypoints || []).map((w) => [w.name, JSON.stringify(w.cam_pos || []), w.yaw_deg ?? 0, w.time_of_day || "--"]),
    "No waypoints saved.",
  ));
  setHost("fixtures-table", dataTable(
    [{ label: "Scene" }, { label: "Files", num: true }, { label: "Status" }, { label: "Commit" }],
    (fJson.fixtures || []).map((f) => [f.scene, f.file_count ?? 0, badge(f.ok ? "OK" : "CORRUPT", f.ok ? "ok" : "bad"), (f.commit_sha || "--").slice(0, 10)]),
    "No fixtures archived.",
  ));

  const cd = document.getElementById("cp-countdown");
  if (cd) cd.textContent = cJson.status?.busy ? "capturing..." : "idle";
  const ps = document.getElementById("bm-pose-summary");
  const kpiPose = document.getElementById("kpi-pose-val");
  const kpiPoseSub = document.getElementById("kpi-pose-sub");
  if (pose.attached) {
    const pp = pose.player_pos || [0, 0, 0, 0];
    const orbitTag = pose.orbit_detected ? " | ORBIT" : "";
    const verTag = pose.offsets_verified ? "verified" : "unverified";
    if (ps) ps.textContent = `Pose: (${pp[0]}, ${pp[1]}, ${pp[2]}) yaw=${pose.yaw_deg} pitch=${pose.pitch_deg} [${verTag}${orbitTag}]`;
    if (kpiPose) kpiPose.textContent = pose.offsets_verified ? "ATTACHED" : "UNVERIFIED";
    if (kpiPoseSub) kpiPoseSub.textContent = `yaw=${pose.yaw_deg} cam_settled=${show(pose.camera_settled)} stream_idle=${show(pose.streaming_idle)}`;
  } else {
    if (ps) ps.textContent = "Pose: detached (Tier-2 disabled)";
    if (kpiPose) kpiPose.textContent = "DETACHED";
    if (kpiPoseSub) kpiPoseSub.textContent = "BenchCtrlV2 detached";
  }

  const readyBadge = document.getElementById("bm-ready-badge");
  if (readyBadge) {
    const settled = Boolean(pose.camera_settled && pose.streaming_idle);
    readyBadge.textContent = pose.attached ? (settled ? "Settled + Idle" : "Settling") : "Unsettled";
    readyBadge.className = `badge badge-${settled ? "ok" : "plain"}`;
  }
  const bmBtn = document.getElementById("bm-apply-btn");
  const tier2Ready = Boolean(pose.attached && pose.offsets_verified === true);
  if (bmBtn) bmBtn.disabled = !tier2Ready;
  const batchBtn = document.getElementById("bm-batch-btn");
  if (batchBtn) batchBtn.disabled = !tier2Ready || Boolean(cJson.status?.busy);
  const orbitBadge = document.getElementById("bm-orbit-badge");
  if (orbitBadge) {
    if (!pose.attached) orbitBadge.textContent = "Detached";
    else if (pose.orbit_detected || cJson.status?.batch_progress?.orbit_detected) orbitBadge.textContent = "ORBIT DETECTED";
    else orbitBadge.textContent = "Camera Locked";
  }
}

document.getElementById("cp-capture-btn")?.addEventListener("click", async () => {
  const scene = document.getElementById("cp-scene").value.trim() || "scene-01";
  const stretch = Number(document.getElementById("cp-stretch").value || 1);
  const beep = Boolean(document.getElementById("cp-beep").checked);
  document.getElementById("cp-countdown").textContent = "capturing...";
  await fetch("/api/copilot/capture", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scene, seconds: 15, frames: 5, stretch, beep }),
  });
  await refreshCopilot();
  const poll = setInterval(async () => {
    try {
      const r = await fetch("/api/copilot/status");
      const j = await r.json();
      if (!j.status?.busy) { clearInterval(poll); await refreshAll(); }
    } catch { clearInterval(poll); }
  }, 1500);
});

document.getElementById("cp-passes-btn")?.addEventListener("click", async () => {
  const scene = document.getElementById("cp-scene").value.trim() || "_live";
  await fetch("/api/copilot/passes-now", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scene }),
  });
  await refreshCopilot();
  setTimeout(() => { refreshAll(); }, 1500);
});

document.getElementById("wp-save-btn")?.addEventListener("click", async () => {
  const name = document.getElementById("wp-name").value.trim() || "waypoint-01";
  await fetch("/api/copilot/waypoints/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, cam_pos: [0, 0, 0], yaw_deg: 0, pitch_deg: 0 }),
  });
  await refreshCopilot();
});

document.getElementById("wp-warp-btn")?.addEventListener("click", async () => {
  const name = document.getElementById("wp-name").value.trim() || "waypoint-01";
  const scene = document.getElementById("cp-scene").value.trim() || "_live";
  await fetch("/api/copilot/warp", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, scene }),
  });
  await refreshCopilot();
});

document.getElementById("lc-apply-btn")?.addEventListener("click", async () => {
  const scene = document.getElementById("cp-scene").value.trim() || "_live";
  const settings = {
    rr: Boolean(document.getElementById("lc-rr")?.checked),
    aniso_16: Boolean(document.getElementById("lc-aniso")?.checked),
    dlss_reactive_mask: Boolean(document.getElementById("lc-reactive")?.checked),
  };
  await fetch("/api/copilot/live-ctrl", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scene, settings }),
  });
  await refreshCopilot();
});

document.getElementById("bm-pose-refresh")?.addEventListener("click", refreshCopilot);
document.getElementById("bm-apply-btn")?.addEventListener("click", async () => {
  const scene = document.getElementById("cp-scene").value.trim() || "_live";
  const payload = { scene };
  const xStr = document.getElementById("bm-x")?.value.trim();
  const yStr = document.getElementById("bm-y")?.value.trim();
  const zStr = document.getElementById("bm-z")?.value.trim();
  const yawStr = document.getElementById("bm-yaw")?.value.trim();
  if (xStr && yStr && zStr) payload.teleport = [Number(xStr), Number(yStr), Number(zStr), Number(yawStr || "0")];
  const tod = document.getElementById("bm-tod")?.value.trim();
  if (tod) payload.time_of_day = tod;
  const freezeEl = document.getElementById("bm-freeze");
  if (freezeEl) payload.freeze_time = Boolean(freezeEl.checked);
  const weather = document.getElementById("bm-weather")?.value.trim();
  if (weather) payload.weather = weather;
  await fetch("/api/copilot/bench-mod", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  await refreshCopilot();
});

document.getElementById("bm-batch-btn")?.addEventListener("click", async () => {
  const scenePrefix = document.getElementById("cp-scene")?.value.trim() || "tier2-batch";
  const settleS = Number(document.getElementById("bm-settle")?.value || 15);
  const orbitGuard = Boolean(document.getElementById("bm-orbit-guard")?.checked);
  const cd = document.getElementById("cp-countdown");
  if (cd) cd.textContent = "batch running...";
  await fetch("/api/copilot/batch-4scene", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scene_prefix: scenePrefix, settle_s: settleS, capture_s: 15, idle_orbit_guard: orbitGuard }),
  });
  await refreshCopilot();
  const poll = setInterval(async () => {
    try {
      const r = await fetch("/api/copilot/status");
      const j = await r.json();
      await refreshCopilot();
      if (!j.status?.busy) { clearInterval(poll); await refreshAll(); }
    } catch { clearInterval(poll); }
  }, 1500);
});

const dlg = document.getElementById("cmd-palette");
const cmdInput = document.getElementById("cmd-input");
const cmdResults = document.getElementById("cmd-results");
const PALETTE_ACTIONS = [
  { label: "Tab 1: Builds & PR Watch", run: () => switchTab("builds") },
  { label: "Tab 2: Before / After Bench", run: () => switchTab("bench") },
  { label: "Tab 3: Visual Gate & 4x NN Diff", run: () => switchTab("visual") },
  { label: "Tab 4: Live Co-Pilot & Fixtures", run: () => switchTab("copilot") },
  { label: "Tab 5: Pass Inspector", run: () => switchTab("passes") },
  { label: "Action: Run Compare", run: () => { switchTab("bench"); runCompare(); } },
  { label: "Action: Check Upstream PRs", run: () => { switchTab("builds"); document.getElementById("pr-refresh-btn")?.click(); } },
  { label: "Action: Refresh All", run: () => refreshAll() },
];
function renderPalette() {
  if (!cmdResults) return;
  const q = (cmdInput?.value || "").trim().toLowerCase();
  cmdResults.innerHTML = "";
  for (const act of PALETTE_ACTIONS.filter((a) => !q || a.label.toLowerCase().includes(q))) {
    cmdResults.appendChild(el("button", {
      className: "palette-item",
      type: "button",
      textContent: act.label,
      onClick: () => { dlg?.close(); act.run(); },
    }));
  }
}
document.getElementById("cmd-palette-trigger")?.addEventListener("click", () => { renderPalette(); dlg?.showModal(); cmdInput?.focus(); });
cmdInput?.addEventListener("input", renderPalette);
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    renderPalette();
    dlg?.showModal();
    cmdInput?.focus();
  }
});

async function refreshAll() {
  const [bRes, rRes, wRes, prRes] = await Promise.all([
    fetch("/api/builds"),
    fetch("/api/runs"),
    fetch("/api/workers"),
    fetch("/api/pr-watch"),
  ]);
  const [bJson, rJson, wJson, prJson] = await Promise.all([bRes.json(), rRes.json(), wRes.json(), prRes.json()]);
  allBuilds = bJson.builds || [];
  allRuns = rJson.runs || [];
  document.getElementById("builds-out").textContent = JSON.stringify(allBuilds, null, 2);
  document.getElementById("runs-out").textContent = JSON.stringify(allRuns, null, 2);
  renderBuilds(allBuilds);
  renderRunsTable(allRuns);
  renderWorkers(wJson);
  renderPrWatch(prJson);

  const pmRuns = allRuns.filter((r) => r.presentmon && r.presentmon.frames > 0);
  populateRunSelect(document.getElementById("cmp-base"), pmRuns.length ? pmRuns : allRuns);
  populateRunSelect(document.getElementById("cmp-head"), pmRuns.length ? pmRuns : allRuns);
  const headSel = document.getElementById("cmp-head");
  if (headSel && headSel.options.length > 1) headSel.selectedIndex = 1;
  populateRunSelect(document.getElementById("vis-run"), allRuns);
  populateRunSelect(document.getElementById("vdiff-base"), allRuns);
  populateRunSelect(document.getElementById("vdiff-head"), allRuns);
  const vHead = document.getElementById("vdiff-head");
  if (vHead && vHead.options.length > 1) vHead.selectedIndex = 1;
  populateRunSelect(document.getElementById("pass-run"), allRuns);

  await refreshCopilot();
  if (pmRuns.length >= 2) await runCompare();
  else renderAttention(allBuilds, null, prJson, null);
  if (allRuns.length >= 1) {
    await runVisualGate();
    await loadPassesForRun();
  }
}

refreshAll();
