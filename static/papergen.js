// Paper studio — drop N screenshots, each becomes an async job: OpenAI vision
// transcribes the lyric/poem card, then gpt-image-1.5 renders a clean paper.
// Jobs run concurrently server-side; this just uploads + polls + downloads.

const $ = (sel) => document.querySelector(sel);

const els = {
  openaiStatus: $("#openai-status"),
  visionModelName: $("#vision-model-name"),
  imageModelName: $("#image-model-name"),
  dropZone: $("#drop-zone"),
  fileInput: $("#file-input"),
  jobsGrid: $("#jobs-grid"),
  resultsToolbar: $("#results-toolbar"),
  resultsCount: $("#results-count"),
  downloadAllBtn: $("#download-all-btn"),
  toast: $("#toast"),
  jobTpl: $("#job-template"),
};

// jobId -> { el, status, error, name, resultUrl, filename }
const jobs = new Map();
let pollTimer = null;

let toastTimer = null;
function toast(msg, isErr = false) {
  els.toast.textContent = msg;
  els.toast.classList.toggle("err", isErr);
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 4000);
}

// ----- Config ------------------------------------------------------------

async function loadConfig() {
  const r = await fetch("/api/papergen/config");
  if (!r.ok) { toast("auth required — go back and log in", true); return; }
  const c = await r.json();
  els.openaiStatus.textContent = `OpenAI: ${c.openai_configured ? "ready" : "missing"}`;
  els.openaiStatus.classList.toggle("ok", !!c.openai_configured);
  els.openaiStatus.classList.toggle("bad", !c.openai_configured);
  els.visionModelName.textContent = c.vision_model;
  els.imageModelName.textContent = c.image_model;
}

// ----- Upload --------------------------------------------------------------

function statusLabel(status) {
  switch (status) {
    case "pending": return "Queued…";
    case "reading": return "Reading screenshot…";
    case "rendering": return "Generating paper…";
    case "done": return "Done";
    case "error": return "Failed";
    default: return status;
  }
}

function addJobCard(name, sourceUrl) {
  const node = els.jobTpl.content.firstElementChild.cloneNode(true);
  node.querySelector(".job-thumb.source").src = sourceUrl;
  node.querySelector(".job-name").textContent = name;
  node.querySelector(".job-status-text").textContent = statusLabel("pending");
  els.jobsGrid.prepend(node);
  return node;
}

function updateJobCard(job) {
  const { el, status, error } = job;
  const overlay = el.querySelector(".job-overlay");
  const spinner = el.querySelector(".spinner");
  const statusText = el.querySelector(".job-status-text");
  const resultImg = el.querySelector(".job-thumb.result");
  const dlBtn = el.querySelector(".download-btn");

  if (status === "done") {
    overlay.classList.add("hidden");
    resultImg.src = job.resultUrl;
    resultImg.hidden = false;
    dlBtn.href = job.resultUrl;
    dlBtn.download = job.filename;
    dlBtn.hidden = false;
  } else if (status === "error") {
    overlay.classList.remove("hidden");
    overlay.classList.add("err");
    spinner.hidden = true;
    statusText.textContent = error ? `Failed: ${error.slice(0, 140)}` : "Failed";
  } else {
    statusText.textContent = statusLabel(status);
  }
  updateResultsToolbar();
}

function updateResultsToolbar() {
  const done = [...jobs.values()].filter((j) => j.status === "done");
  const total = jobs.size;
  els.resultsToolbar.hidden = total === 0;
  els.resultsCount.textContent = `${done.length}/${total} ready`;
  els.downloadAllBtn.disabled = done.length === 0;
}

async function uploadFile(file) {
  const sourceUrl = URL.createObjectURL(file);
  const el = addJobCard(file.name, sourceUrl);
  const form = new FormData();
  form.append("file", file);

  let jobId;
  try {
    const r = await fetch("/api/papergen/jobs", { method: "POST", body: form });
    if (!r.ok) throw new Error(await r.text());
    ({ job_id: jobId } = await r.json());
  } catch (e) {
    const job = { el, status: "error", error: String(e.message || e), name: file.name };
    updateJobCard(job);
    return;
  }

  const job = { el, status: "pending", error: null, name: file.name, resultUrl: null, filename: "" };
  jobs.set(jobId, job);
  updateJobCard(job);
  ensurePolling();
}

function ensurePolling() {
  if (pollTimer) return;
  pollTimer = setInterval(pollActiveJobs, 1500);
}

async function pollActiveJobs() {
  const active = [...jobs.entries()].filter(
    ([, j]) => j.status !== "done" && j.status !== "error"
  );
  if (active.length === 0) {
    clearInterval(pollTimer);
    pollTimer = null;
    return;
  }
  await Promise.all(active.map(([jobId, job]) => pollOne(jobId, job)));
}

async function pollOne(jobId, job) {
  let data;
  try {
    const r = await fetch(`/api/papergen/jobs/${jobId}`);
    if (!r.ok) throw new Error(await r.text());
    data = await r.json();
  } catch (e) {
    job.status = "error";
    job.error = String(e.message || e);
    updateJobCard(job);
    return;
  }

  job.status = data.status;
  job.error = data.error;

  if (data.status === "done" && data.has_image) {
    try {
      const r = await fetch(`/api/papergen/jobs/${jobId}/image`);
      if (!r.ok) throw new Error(await r.text());
      const blob = await r.blob();
      job.resultUrl = URL.createObjectURL(blob);
      const title = data.extracted?.title_hanzi || jobId;
      job.filename = `${title}.png`;
    } catch (e) {
      job.status = "error";
      job.error = String(e.message || e);
    }
  }
  updateJobCard(job);
}

// ----- Download all ---------------------------------------------------------

els.downloadAllBtn.addEventListener("click", () => {
  const done = [...jobs.values()].filter((j) => j.status === "done" && j.resultUrl);
  done.forEach((job, i) => {
    setTimeout(() => {
      const a = document.createElement("a");
      a.href = job.resultUrl;
      a.download = job.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
    }, i * 350);
  });
});

// ----- Drop zone / file picker -----------------------------------------------

function handleFiles(fileList) {
  const files = Array.from(fileList || []).filter((f) => f.type.startsWith("image/"));
  if (!files.length) return;
  files.forEach(uploadFile);
}

els.dropZone.addEventListener("click", (e) => {
  if (e.target.closest("label.link")) return;
  els.fileInput.click();
});
els.fileInput.addEventListener("change", (e) => {
  handleFiles(e.target.files);
  e.target.value = "";
});
["dragenter", "dragover"].forEach((ev) =>
  els.dropZone.addEventListener(ev, (e) => {
    e.preventDefault();
    els.dropZone.classList.add("drag");
  })
);
["dragleave", "drop"].forEach((ev) =>
  els.dropZone.addEventListener(ev, (e) => {
    e.preventDefault();
    els.dropZone.classList.remove("drag");
  })
);
els.dropZone.addEventListener("drop", (e) => {
  handleFiles(e.dataTransfer?.files);
});

// ----- Boot ------------------------------------------------------------------

loadConfig();
