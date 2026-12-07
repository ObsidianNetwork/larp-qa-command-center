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

const presetSel = document.getElementById("cp-preset");
const presetEnv = document.getElementById("cp-preset-env");
const syncPreset = () => { if (presetEnv && presetSel) presetEnv.textContent = presetSel.value; };
presetSel?.addEventListener("change", syncPreset);
syncPreset();

const stretchSlider = document.getElementById("pass-stretch");
const stretchVal = document.getElementById("pass-stretch-val");
stretchSlider?.addEventListener("input", () => { if (stretchVal) stretchVal.textContent = `${stretchSlider.value}x`; });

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
  await refresh();
});

async function refresh() {
  const [bRes, rRes, cRes, fRes] = await Promise.all([
    fetch("/api/builds"),
    fetch("/api/runs"),
    fetch("/api/copilot/status"),
    fetch("/api/fixtures"),
  ]);
  const [bJson, rJson, cJson, fJson] = await Promise.all([bRes.json(), rRes.json(), cRes.json(), fRes.json()]);
  document.getElementById("builds-out").textContent = JSON.stringify(bJson.builds, null, 2);
  document.getElementById("runs-out").textContent = JSON.stringify(rJson.runs, null, 2);
  document.getElementById("copilot-out").textContent = JSON.stringify({ status: cJson.status, fixtures: fJson }, null, 2);
  const cd = document.getElementById("cp-countdown");
  if (cd) cd.textContent = cJson.status?.busy ? "capturing..." : "idle";
}
refresh();
