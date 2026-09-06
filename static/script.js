(async function () {
  // Tab switching
  const tabs = document.querySelectorAll(".tab");
  const panels = ["words", "exam", "pack"];

  tabs.forEach(t => t.addEventListener("click", () => {
    tabs.forEach(x => x.classList.toggle("active", x === t));
    panels.forEach(p => { document.getElementById("panel-" + p).hidden = t.dataset.tab !== p; });
  }));

  // Populate voice dropdowns from server defaults
  const defaults = await fetch("/api/defaults").then(r => r.json());
  // Two voices, and the only thing anyone picks between them is the gender —
  // so that is what the dropdown says. The Gemini voice name stays the value.
  const VOICE_LABEL = { Aoede: "Female", Charon: "Male" };
  const fill = (id, opts, selected) => {
    const el = document.getElementById(id);
    el.innerHTML = "";
    opts.forEach(v => {
      const o = document.createElement("option");
      o.value = v; o.textContent = VOICE_LABEL[v] || v;
      if (v === selected) o.selected = true;
      el.appendChild(o);
    });
  };
  // Two voices, the same pair the phone app speaks with: Aoede / Charon.
  const female = defaults.female_voices[0], male = defaults.male_voices[0];
  fill("w-voice", [...defaults.female_voices, ...defaults.male_voices], female);
  fill("e-female", defaults.female_voices, female);
  fill("e-male", defaults.male_voices, male);

  // Generic job submit + poll
  async function submitJob(endpoint, form, progressEl, barEl, statusEl, dlEl) {
    const fd = new FormData(form);
    progressEl.hidden = false;
    dlEl.hidden = true;
    barEl.style.width = "0%";
    statusEl.textContent = "Uploading…";

    let resp;
    try {
      resp = await fetch(endpoint, { method: "POST", body: fd });
    } catch (e) {
      statusEl.textContent = "Upload failed: " + e.message;
      return;
    }
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }));
      statusEl.textContent = "Error: " + (err.detail || resp.statusText);
      return;
    }
    const { job_id } = await resp.json();
    statusEl.textContent = "Queued…";

    while (true) {
      await new Promise(r => setTimeout(r, 1200));
      const j = await fetch(`/api/jobs/${job_id}`).then(r => r.json());
      const pct = j.total ? Math.round((j.done / j.total) * 100) : 0;
      barEl.style.width = pct + "%";
      if (j.status === "running" || j.status === "pending") {
        statusEl.textContent = `Processing ${j.done}/${j.total}` +
          (j.current ? ` — ${j.current}` : "") + ` (${pct}%)`;
      } else if (j.status === "done") {
        const reused = j.reused ? ` (${j.reused} re-used from the HSK bank)` : "";
        statusEl.textContent = `Done — ${j.done}/${j.total} items${reused}. Click below to download.`;
        dlEl.hidden = false;
        dlEl.href = `/api/jobs/${job_id}/download`;
        dlEl.textContent = `Download ${j.filename}`;
        return;
      } else {
        statusEl.textContent = "Failed: " + (j.error || "unknown error");
        return;
      }
    }
  }

  document.getElementById("form-words").addEventListener("submit", ev => {
    ev.preventDefault();
    submitJob("/api/words", ev.target,
      document.getElementById("progress-words"),
      document.getElementById("bar-words"),
      document.getElementById("status-words"),
      document.getElementById("dl-words"));
  });
  document.getElementById("form-exam").addEventListener("submit", ev => {
    ev.preventDefault();
    submitJob("/api/exam", ev.target,
      document.getElementById("progress-exam"),
      document.getElementById("bar-exam"),
      document.getElementById("status-exam"),
      document.getElementById("dl-exam"));
  });

  // ===== HSK audio pack =====
  const packLevels = document.getElementById("pack-levels");
  const packCount  = document.getElementById("pack-count");
  ["1", "2", "3", "4", "5", "6"].forEach(lv => {
    const l = document.createElement("label");
    l.innerHTML = `<input type="checkbox" value="${lv}" checked> HSK ${lv}`;
    packLevels.appendChild(l);
  });
  const packChosen = () =>
    [...packLevels.querySelectorAll("input:checked")].map(i => i.value);

  fetch("/api/hsk/counts").then(r => r.json()).then(d => {
    packLevels.querySelectorAll("label").forEach(l => {
      const lv = l.querySelector("input").value;
      if (d.counts[lv] != null) l.lastChild.textContent = ` HSK ${lv} (${d.counts[lv]})`;
    });
    const update = () => {
      const n = packChosen().reduce((a, lv) => a + (d.counts[lv] || 0), 0);
      packCount.textContent = n ? `${n} MP3 files selected` : "Pick at least one level.";
    };
    packLevels.addEventListener("change", update);
    update();
  }).catch(() => { packCount.textContent = ""; });

  document.getElementById("pack-dl").addEventListener("click", () => {
    const chosen = packChosen();
    if (!chosen.length) { packCount.textContent = "Pick at least one level."; return; }
    window.location.href = "/api/hsk/pack?levels=" + chosen.join(",");
  });

})();
