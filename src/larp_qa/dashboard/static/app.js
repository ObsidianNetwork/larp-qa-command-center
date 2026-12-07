const tabs = document.querySelectorAll(".tab");
const panels = document.querySelectorAll(".panel");
for (const btn of tabs) {
  btn.addEventListener("click", () => {
    tabs.forEach((b) => b.classList.remove("active"));
    panels.forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`)?.classList.add("active");
  });
}

let allRuns = [];
let currentPasses = [];
let lastVisualResult = null;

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

function renderCompareTable(comp, baseLabel, headLabel) {
  const b = comp.base, h = comp.head, d = comp.delta;
  const rows = [
    ["FPS mean", "fps_mean", ""],
    ["1% low FPS", "fps_1pct_low", ""],
    ["0.1% low FPS", "fps_0_1pct_low", ""],
    ["FrameTime p50", "ft_p50_ms", " ms"],
    ["FrameTime p99", "ft_p99_ms", " ms"],
    ["FrameTime p999", "ft_p999_ms", " ms"],
    ["FrameTime max", "ft_max_ms", " ms"],
    ["Stalls >150ms/min", "stalls_150_per_min", ""],
    ["Stalls >250ms/min", "stalls_250_per_min", ""],
  ];
  const tbl = document.createElement("table");
  tbl.className = "cmp-tbl";
  const thead = document.createElement("thead");
  const htr = document.createElement("tr");
  for (const htxt of ["Metric", baseLabel, headLabel, "Delta"]) {
    const th = document.createElement("th");
    th.textContent = String(htxt);
    htr.appendChild(th);
  }
  thead.appendChild(htr);
  tbl.appendChild(thead);
  const tb = document.createElement("tbody");
  for (const [label, key, unit] of rows) {
    const tr = document.createElement("tr");
    const bv = b[key] != null ? `${b[key]}${unit}` : "n/a";
    const hv = h[key] != null ? `${h[key]}${unit}` : "n/a";
    const dv = d[key] != null ? `${d[key] >= 0 ? "+" : ""}${d[key].toFixed(2)}${unit}` : "n/a";
    for (const ctxt of [label, bv, hv, dv]) {
      const td = document.createElement("td");
      td.textContent = String(ctxt);
      tr.appendChild(td);
    }
    tb.appendChild(tr);
  }
  tbl.appendChild(tb);
  const host = document.getElementById("cmp-table");
  if (host) { host.innerHTML = ""; host.appendChild(tbl); }
  const badges = document.getElementById("p99-badges");
  if (badges) {
    badges.innerHTML = "";
    for (const txt of [
      `FPS: ${b.fps_mean ?? "n/a"} -> ${h.fps_mean ?? "n/a"}`,
      `p99: ${b.ft_p99_ms ?? "n/a"} -> ${h.ft_p99_ms ?? "n/a"} ms`,
      `max: ${b.ft_max_ms ?? "n/a"} -> ${h.ft_max_ms ?? "n/a"} ms`,
    ]) {
      const sp = document.createElement("span");
      sp.className = "pill";
      sp.textContent = txt;
      badges.appendChild(sp);
    }
  }
}

async function runCompare() {
  const b = parseRunVal(document.getElementById("cmp-base")?.value);
  const h = parseRunVal(document.getElementById("cmp-head")?.value);
  if (!b.run || !h.run) return;
  const q = new URLSearchParams({ base_build: b.build, base_run: b.run, head_build: h.build, head_run: h.run });
  const res = await fetch(`/api/compare?${q}`);
  const data = await res.json();
  if (!data.ok) {
    document.getElementById("cmp-md").textContent = `Compare error: ${data.error || "unknown"}`;
    return;
  }
  renderCompareTable(data.compare, b.run, h.run);
  document.getElementById("cmp-md").textContent = data.markdown;
}

function renderVisualThumbs() {
  const host = document.getElementById("vis-thumbs");
  if (!host || !lastVisualResult) return;
  const { build, run, visual } = lastVisualResult;
  const stretch = document.getElementById("visual-stretch10x")?.checked ? "10" : "1";
  host.innerHTML = "";
  for (const im of (visual.images || [])) {
    const fig = document.createElement("figure");
    const img = document.createElement("img");
    const q = new URLSearchParams({ build, run, file: `captures/${im.name}`, mode: "raw", stretch });
    img.src = `/api/image?${q}`;
    img.alt = im.name;
    const cap = document.createElement("figcaption");
    cap.textContent = `${im.name} (${stretch}x) | C=${im.artifact_c_speckles?.per_mp_ge20}/MP | A=${im.artifact_a_shadow_blocks?.strict_black_tiles}`;
    fig.appendChild(img);
    fig.appendChild(cap);
    host.appendChild(fig);
  }
}

async function runVisualGate() {
  const { build, run } = parseRunVal(document.getElementById("vis-run")?.value);
  if (!run) return;
  const q = new URLSearchParams({ build, run });
  const res = await fetch(`/api/visual?${q}`);
  const data = await res.json();
  document.getElementById("visual-out").textContent = JSON.stringify(data, null, 2);
  if (data.ok && data.visual) {
    lastVisualResult = { build, run, visual: data.visual };
    renderVisualThumbs();
  }
}

function updatePassImages() {
  const { build, run } = parseRunVal(document.getElementById("pass-run")?.value);
  const file = document.getElementById("pass-file")?.value || "";
  const mode = document.getElementById("pass-mode")?.value || "raw";
  const stretch = document.getElementById("pass-stretch")?.value || "1";
  const stretchVal = document.getElementById("pass-stretch-val");
  if (stretchVal) stretchVal.textContent = `${stretch}x`;
  if (!run || !file) return;
  const rawPass = currentPasses.find((p) => p.file.toLowerCase().endsWith(".png")) || { file };
  const rawImg = document.getElementById("pass-img-raw");
  const bufImg = document.getElementById("pass-img-buf");
  if (rawImg) {
    const qRaw = new URLSearchParams({ build, run, file: rawPass.file, mode: "raw", stretch: "1" });
    rawImg.src = `/api/image?${qRaw}`;
  }
  if (bufImg) {
    const qBuf = new URLSearchParams({ build, run, file, mode, stretch });
    bufImg.src = `/api/image?${qBuf}`;
  }
}

async function loadPassesForRun() {
  const { build, run } = parseRunVal(document.getElementById("pass-run")?.value);
  if (!run) return;
  const q = new URLSearchParams({ build, run });
  const res = await fetch(`/api/passes?${q}`);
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
  updatePassImages();
}

const presetSel = document.getElementById("cp-preset");
const presetEnv = document.getElementById("cp-preset-env");
const syncPreset = () => { if (presetEnv && presetSel) presetEnv.textContent = presetSel.value; };
presetSel?.addEventListener("change", syncPreset);
syncPreset();

document.getElementById("cmp-btn")?.addEventListener("click", runCompare);
document.getElementById("vis-run-btn")?.addEventListener("click", runVisualGate);
document.getElementById("visual-stretch10x")?.addEventListener("change", renderVisualThumbs);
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
  const cd = document.getElementById("cp-countdown");
  if (cd) cd.textContent = cJson.status?.busy ? "capturing..." : "idle";
  const ps = document.getElementById("bm-pose-summary");
  if (ps) {
    if (pose.attached) {
      const pp = pose.player_pos || [0, 0, 0, 0];
      const orbitTag = pose.orbit_detected ? " | ORBIT" : "";
      const verTag = pose.offsets_verified ? "verified" : "unverified";
      ps.textContent = `Pose: (${pp[0]}, ${pp[1]}, ${pp[2]}) yaw=${pose.yaw_deg} pitch=${pose.pitch_deg} [${verTag}${orbitTag}]`;
    } else {
      ps.textContent = "Pose: detached (Tier-2 disabled)";
    }
  }
  const bmBtn = document.getElementById("bm-apply-btn");
  const tier2Ready = Boolean(pose.attached && pose.offsets_verified === true);
  if (bmBtn) bmBtn.disabled = !tier2Ready;
  const batchBtn = document.getElementById("bm-batch-btn");
  if (batchBtn) batchBtn.disabled = !tier2Ready || Boolean(cJson.status?.busy);
  const orbitBadge = document.getElementById("bm-orbit-badge");
  if (orbitBadge) {
    if (!pose.attached) {
      orbitBadge.textContent = "Detached";
    } else if (pose.orbit_detected || cJson.status?.batch_progress?.orbit_detected) {
      orbitBadge.textContent = "ORBIT DETECTED";
    } else {
      orbitBadge.textContent = "Camera Locked";
    }
  }
}

document.getElementById("cp-capture-btn")?.addEventListener("click", async () => {
  const scene = document.getElementById("cp-scene").value.trim() || "scene-01";
  const stretch = Number(document.getElementById("cp-stretch").value || 1);
  const beep = Boolean(document.getElementById("cp-beep").checked);
  const cd = document.getElementById("cp-countdown");
  cd.textContent = "capturing...";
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
      if (!j.status?.busy) {
        clearInterval(poll);
        await refreshAll();
      }
    } catch {
      clearInterval(poll);
    }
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
  if (xStr && yStr && zStr) {
    payload.teleport = [Number(xStr), Number(yStr), Number(zStr), Number(yawStr || "0")];
  }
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
      if (!j.status?.busy) {
        clearInterval(poll);
        await refreshAll();
      }
    } catch {
      clearInterval(poll);
    }
  }, 1500);
});

async function refreshAll() {
  const [bRes, rRes] = await Promise.all([fetch("/api/builds"), fetch("/api/runs")]);
  const [bJson, rJson] = await Promise.all([bRes.json(), rRes.json()]);
  allRuns = rJson.runs || [];
  document.getElementById("builds-out").textContent = JSON.stringify(bJson.builds, null, 2);
  document.getElementById("runs-out").textContent = JSON.stringify(allRuns, null, 2);

  const pmRuns = allRuns.filter((r) => r.presentmon && r.presentmon.frames > 0);
  populateRunSelect(document.getElementById("cmp-base"), pmRuns.length ? pmRuns : allRuns);
  populateRunSelect(document.getElementById("cmp-head"), pmRuns.length ? pmRuns : allRuns);
  const headSel = document.getElementById("cmp-head");
  if (headSel && headSel.options.length > 1) headSel.selectedIndex = 1;
  populateRunSelect(document.getElementById("vis-run"), allRuns);
  populateRunSelect(document.getElementById("pass-run"), allRuns);

  await refreshCopilot();
  if (pmRuns.length >= 2) await runCompare();
  if (allRuns.length >= 1) {
    await runVisualGate();
    await loadPassesForRun();
  }
}

refreshAll();
