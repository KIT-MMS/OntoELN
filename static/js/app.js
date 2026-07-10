console.log("✅ app.js loaded");

// ── Fetch list of uploaded files ──────────────────────────────────────────────
async function fetchFiles() {
  const res = await fetch("/files");
  return res.json();
}

// ── Fetch Kadi4Mat instances from .kadiconfig ─────────────────────────────────
async function fetchInstances() {
  const res = await fetch("/instances");
  return res.json();
}

// ── Render uploaded-files dropdown ───────────────────────────────────────────
function renderFilesDropdown(files) {
  const select = document.getElementById("select-file");
  const currentValue = select.value;

  select.innerHTML = "";
  if (files.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "-- No files uploaded yet --";
    select.appendChild(opt);
  } else {
    files.forEach(fname => {
      const opt = document.createElement("option");
      opt.value = fname;
      opt.textContent = fname;
      select.appendChild(opt);
    });
    // Keep previous selection, or default to most-recent
    if (currentValue && files.includes(currentValue)) {
      select.value = currentValue;
    } else {
      select.value = files[files.length - 1];
    }
  }
}

// ── Render instances dropdown ─────────────────────────────────────────────────
function renderInstancesDropdown(data) {
  const select  = document.getElementById("select-instance");
  const msgBox  = document.getElementById("instance-msg");
  const { instances = [], default: defaultInst = null, warning = null } = data;

  select.innerHTML = "";

  if (instances.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "-- No instances found --";
    select.appendChild(opt);
    if (warning) showMessage(msgBox, "error", "⚠ " + warning);
    return;
  }

  instances.forEach(name => {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name === defaultInst ? name + "  (default)" : name;
    select.appendChild(opt);
  });

  // Default instance is already first; also set it as selected
  select.value = instances[0];

  if (warning) showMessage(msgBox, "error", "⚠ " + warning);
}

// ── Utility: show a message box ───────────────────────────────────────────────
function showMessage(element, type, text) {
  element.textContent = text;
  element.className = `msg-box ${type}`;
  element.classList.remove("hidden");
}

// ── Main ──────────────────────────────────────────────────────────────────────
document.addEventListener("DOMContentLoaded", async () => {
  const dropZone   = document.getElementById("drop-zone");
  const fileInput  = document.getElementById("file-input");
  const uploadMsg  = document.getElementById("upload-msg");

  const selectFile     = document.getElementById("select-file");
  const selectInstance = document.getElementById("select-instance");
  const convertBtn     = document.getElementById("convert-btn");

  const progressArea = document.getElementById("progress-area");
  const progressBar  = document.getElementById("progress-bar");
  const progressText = document.getElementById("progress-text");
  const resultBox    = document.getElementById("result");

  // ── Initial data load ──────────────────────────────────────────────────────
  const [files, instanceData] = await Promise.all([fetchFiles(), fetchInstances()]);
  renderFilesDropdown(files);
  renderInstancesDropdown(instanceData);

  async function refreshFiles() {
    renderFilesDropdown(await fetchFiles());
  }

  // ── Drag-and-drop wiring ───────────────────────────────────────────────────
  ["dragenter", "dragover", "dragleave", "drop"].forEach(evt => {
    dropZone.addEventListener(evt, e => { e.preventDefault(); e.stopPropagation(); }, false);
    document.body.addEventListener(evt, e => { e.preventDefault(); e.stopPropagation(); }, false);
  });
  ["dragenter", "dragover"].forEach(evt =>
    dropZone.addEventListener(evt, () => dropZone.classList.add("dragover"), false));
  ["dragleave", "drop"].forEach(evt =>
    dropZone.addEventListener(evt, () => dropZone.classList.remove("dragover"), false));

  dropZone.addEventListener("drop", e => {
    if (e.dataTransfer.files.length > 0) handleUpload(e.dataTransfer.files[0]);
  });
  fileInput.addEventListener("change", () => {
    if (fileInput.files.length > 0) handleUpload(fileInput.files[0]);
  });

  // ── Allowed extensions (client-side pre-check) ────────────────────────────
  const ALLOWED_EXTENSIONS = [
    ".ttl", ".turtle", ".owl", ".rdf", ".xml",
    ".nt", ".n3", ".jsonld", ".trig", ".nq", ".nquads"
  ];

  // ── Upload handler ─────────────────────────────────────────────────────────
  async function handleUpload(file) {
    progressArea.classList.add("hidden");
    resultBox.classList.add("hidden");
    if (!file) return;

    const ext = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
    if (!ALLOWED_EXTENSIONS.includes(ext)) {
      showMessage(uploadMsg, "error",
        'Unsupported file type "' + ext + '". Supported: ' + ALLOWED_EXTENSIONS.join(", "));
      fileInput.value = "";
      return;
    }

    const form = new FormData();
    form.append("file", file, file.name);
    showMessage(uploadMsg, "info", "Uploading " + file.name + "...");

    try {
      const res  = await fetch("/upload", { method: "POST", body: form });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Upload failed");

      showMessage(uploadMsg, "success", "✓ Successfully uploaded: " + data.filename);
      await refreshFiles();
      selectFile.value = data.filename;
      document.getElementById("convert-btn").scrollIntoView({ behavior: "smooth", block: "center" });
    } catch (err) {
      showMessage(uploadMsg, "error", "Upload error: " + err.message);
    }
    fileInput.value = "";
  }

  selectFile.addEventListener("change", () => {
    progressArea.classList.add("hidden");
    resultBox.classList.add("hidden");
  });

  // ── Convert handler ────────────────────────────────────────────────────────
  const SVG_ARROW = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right:8px;vertical-align:middle;"><path d="M5 12h14"></path><path d="m12 5 7 7-7 7"></path></svg>`;

  convertBtn.addEventListener("click", async () => {
    const filename = selectFile.value;
    const kadiInstance = selectInstance.value;

    if (!filename) {
      showMessage(uploadMsg, "error", "Please upload or select a file first.");
      return;
    }
    if (!kadiInstance) {
      showMessage(uploadMsg, "error", "Please select a Kadi4Mat instance.");
      return;
    }

    convertBtn.disabled = true;
    convertBtn.innerHTML = "Working...";
    progressArea.classList.remove("hidden");
    resultBox.classList.add("hidden");
    progressBar.value = 0;
    progressText.textContent = "Starting mapping...";

    const es = new EventSource("/progress");
    es.onmessage = evt => {
      try {
        const payload = JSON.parse(evt.data);
        progressBar.value = payload.progress || 0;

        if (payload.status === "done") {
          progressText.textContent = "Mapping complete.";
          showMessage(resultBox, "success", "✅ Mapping finished successfully.");
          es.close();
          convertBtn.disabled = false;
          convertBtn.innerHTML = SVG_ARROW + " Start Mapping";
        } else if (payload.status === "error") {
          progressText.textContent = "";
          showMessage(resultBox, "error", "❌ Error: " + (payload.message || "unknown"));
          es.close();
          convertBtn.disabled = false;
          convertBtn.innerHTML = SVG_ARROW + " Start Mapping";
        } else {
          progressText.textContent = payload.message || payload.status || "Working...";
        }
      } catch (err) {
        console.error("Invalid progress payload", err);
      }
    };

    try {
      const res  = await fetch("/convert", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename: filename, kadi_instance: kadiInstance }),
      });
      const data = await res.json();

      if (!res.ok) {
        showMessage(resultBox, "error", "Failed to start mapping: " + (data.error || JSON.stringify(data)));
        es.close();
        convertBtn.disabled = false;
        convertBtn.innerHTML = SVG_ARROW + " Start Mapping";
      }
    } catch (err) {
      showMessage(resultBox, "error", "Request failed: " + err.message);
      es.close();
      convertBtn.disabled = false;
      convertBtn.innerHTML = SVG_ARROW + " Start Mapping";
    }
  });
});
