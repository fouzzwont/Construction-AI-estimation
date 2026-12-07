/* Construction AI Estimation - front end controller */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const DEFAULT_CUR = window.APP.currency || "₹";
  let CUR = DEFAULT_CUR;
  let CUR_DECIMALS = 0;
  const LIMIT_MB = window.APP.uploadLimit || 80;
  const STORAGE_MODE = window.APP.storageMode || "direct";

  const el = {
    dropzone: $("#dropzone"),
    fileInput: $("#fileInput"),
    dzIcon: $("#dzIcon"),
    dzFile: $("#dzFile"),
    dzFileName: $("#dzFileName"),
    dzFileSize: $("#dzFileSize"),
    analyseBtn: $("#analyseBtn"),
    analyseLabel: $("#analyseLabel"),
    analyseHint: $("#analyseHint"),
    sampleLink: $("#sampleLink"),
    projectName: $("#projectName"),
    scaleSelect: $("#scaleSelect"),
    marketSelect: $("#marketSelect"),
    displayCurrency: $("#displayCurrency"),
    consentCheck: $("#consentCheck"),
    progressWrap: $("#progressWrap"),
    progressStage: $("#progressStage"),
    progressPct: $("#progressPct"),
    progressBar: $("#progressBar"),
    steps: $("#steps"),
    errorBox: $("#errorBox"),
    resultsPanel: $("#resultsPanel"),
    resultSubtitle: $("#resultSubtitle"),
    tiles: $("#tiles"),
    warningBox: $("#warningBox"),
    boqBody: $("#boqTable tbody"),
    rebarBody: $("#rebarTable tbody"),
    rebarEmpty: $("#rebarEmpty"),
    totalsBox: $("#totalsBox"),
    pageTabs: $("#pageTabs"),
    pageImage: $("#pageImage"),
    legend: $("#legend"),
    assumptionList: $("#assumptionList"),
    pageNotes: $("#pageNotes"),
    csvBtn: $("#csvBtn"),
    pdfBtn: $("#pdfBtn"),
    resetBtn: $("#resetBtn"),
  };

  let selectedFile = null;
  let jobId = null;
  let pollTimer = null;
  let currentPage = 0;
  let analysing = false;

  // ------------------------------------------------------------------ //
  // helpers
  // ------------------------------------------------------------------ //
  const fmtNum = (v, d = 2) =>
    Number(v || 0).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });

  const fmtMoney = (v) =>
    CUR +
    Number(v || 0).toLocaleString(undefined, {
      minimumFractionDigits: CUR_DECIMALS,
      maximumFractionDigits: CUR_DECIMALS,
    });

  const fmtDisplayMoney = (v, code) => {
    const amount = Number(v || 0);
    try {
      return new Intl.NumberFormat(undefined, {
        style: "currency",
        currency: code,
        maximumFractionDigits: 0,
      }).format(amount);
    } catch {
      return `${code} ${amount.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
    }
  };

  const fmtBytes = (b) => {
    if (!b) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    const i = Math.floor(Math.log(b) / Math.log(1024));
    return `${(b / Math.pow(1024, i)).toFixed(i ? 1 : 0)} ${units[i]}`;
  };

  function showError(msg) {
    el.errorBox.hidden = false;
    el.errorBox.textContent = msg;
    el.analyseBtn.disabled = !selectedFile;
  }

  function clearError() {
    el.errorBox.hidden = true;
    el.errorBox.textContent = "";
  }

  function updateAnalyseHint() {
    if (!el.analyseHint) return;
    el.analyseHint.hidden = !!selectedFile || analysing;
  }

  function setFlowStep(index) {
    $$(".stepper-item").forEach((item, i) => {
      item.classList.toggle("is-active", i === index);
      item.classList.toggle("is-done", i < index);
      if (i === index) item.setAttribute("aria-current", "step");
      else item.removeAttribute("aria-current");
    });
  }

  // ------------------------------------------------------------------ //
  // file selection
  // ------------------------------------------------------------------ //
  function setFile(file) {
    if (!file) return;
    if (!/\.pdf$/i.test(file.name)) {
      showError("That file is not a PDF. Please upload a drawing in PDF format.");
      return;
    }
    if (file.size > LIMIT_MB * 1024 * 1024) {
      showError(
        `That file is ${fmtBytes(file.size)}. This deployment accepts PDFs up to ${LIMIT_MB} MB.`
      );
      return;
    }
    selectedFile = file;
    clearError();
    el.dzFile.hidden = false;
    el.dzFileName.textContent = file.name;
    el.dzFileSize.textContent = fmtBytes(file.size);
    el.dropzone.classList.add("has-file");
    el.dzIcon.style.display = "none";
    el.dropzone.querySelector(".dz-title").textContent = "Drawing ready";
    el.dropzone.querySelector(".dz-sub").innerHTML = "Click to choose a different file";
    el.analyseBtn.disabled = false;
    setFlowStep(0);
    updateAnalyseHint();
  }

  // Some browsers fire a synthetic click on the dropzone after a drop. Without
  // this guard the file picker would reopen over the freshly dropped file.
  let droppedRecently = false;

  el.dropzone.addEventListener("click", () => {
    if (droppedRecently) return;
    el.fileInput.click();
  });
  el.dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); el.fileInput.click(); }
  });
  el.fileInput.addEventListener("change", (e) => setFile(e.target.files[0]));

  if (el.sampleLink) {
    el.sampleLink.addEventListener("click", async (e) => {
      e.preventDefault();
      clearError();
      el.sampleLink.classList.add("is-loading");
      el.sampleLink.setAttribute("aria-busy", "true");
      try {
        const res = await fetch(el.sampleLink.href);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        setFile(new File([blob], "sample-drawing.pdf", { type: "application/pdf" }));
        el.dropzone.focus({ preventScroll: true });
      } catch (err) {
        showError("Could not load the sample drawing. Upload a PDF instead.");
      } finally {
        el.sampleLink.classList.remove("is-loading");
        el.sampleLink.removeAttribute("aria-busy");
      }
    });
  }

  ["dragenter", "dragover"].forEach((ev) =>
    el.dropzone.addEventListener(ev, (e) => { e.preventDefault(); el.dropzone.classList.add("drag"); })
  );
  ["dragleave", "drop"].forEach((ev) =>
    el.dropzone.addEventListener(ev, (e) => { e.preventDefault(); el.dropzone.classList.remove("drag"); })
  );
  el.dropzone.addEventListener("drop", (e) => {
    droppedRecently = true;
    setTimeout(() => { droppedRecently = false; }, 0);
    setFile(e.dataTransfer.files[0]);
  });

  el.scaleSelect.addEventListener("change", () => {
    const v = el.scaleSelect.value;
    $("#scaleHint").textContent = v
      ? `Scale forced to 1:${v}. Use this when the title block is missing.`
      : "Leave on auto — the engine reads the title block and dimension lines.";
  });

  // ------------------------------------------------------------------ //
  // analysis
  // ------------------------------------------------------------------ //
  el.analyseBtn.addEventListener("click", startAnalysis);

  async function startAnalysis() {
    if (!selectedFile) return;
    clearError();
    analysing = true;
    updateAnalyseHint();
    setFlowStep(1);
    el.analyseBtn.disabled = true;
    el.analyseLabel.textContent = "Analysing…";
    el.progressWrap.hidden = false;
    el.resultsPanel.hidden = true;
    setProgress(0, "Uploading drawing…");
    setSteps(-1);

    try {
      if (STORAGE_MODE === "r2") {
        // Vercel rejects request bodies above 4.5 MB, so the browser uploads
        // the PDF directly to R2 and only the object key reaches Flask.
        setProgress(0, "Preparing secure upload…");
        const metaRes = await fetch("/api/upload-url", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ filename: selectedFile.name, size: selectedFile.size }),
        });
        const meta = await metaRes.json();
        if (!metaRes.ok) throw new Error(meta.error || "Could not prepare the upload.");

        await uploadToR2(meta.upload_url, selectedFile);

        setProgress(0.4, "Analysing drawing…");
        const res = await fetch("/api/analyse", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            job_id: meta.job_id,
            key: meta.key,
            scale: el.scaleSelect.value,
            market: el.marketSelect.value,
            display_currency: el.displayCurrency ? el.displayCurrency.value : "",
            project_name: el.projectName.value.trim(),
            consent: !!(el.consentCheck && el.consentCheck.checked),
          }),
        });
        await handleUploadResponse(res);
        return;
      }

      const fd = new FormData();
      fd.append("pdf", selectedFile);
      if (el.scaleSelect.value) fd.append("scale", el.scaleSelect.value);
      if (el.marketSelect.value) fd.append("market", el.marketSelect.value);
      if (el.displayCurrency && el.displayCurrency.value)
        fd.append("display_currency", el.displayCurrency.value);
      if (el.projectName.value.trim()) fd.append("project_name", el.projectName.value.trim());
      fd.append("consent", el.consentCheck && el.consentCheck.checked ? "true" : "false");

      const res = await fetch("/api/upload", { method: "POST", body: fd });
      await handleUploadResponse(res);
    } catch (err) {
      showError(err.message || "Something went wrong during upload.");
      analysing = false;
      updateAnalyseHint();
      el.analyseBtn.disabled = false;
      el.analyseLabel.textContent = "Analyse drawing";
      el.progressWrap.hidden = true;
    }
  }

  function uploadToR2(url, file) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", url);
      xhr.timeout = 60 * 60 * 1000;
      xhr.setRequestHeader("Content-Type", "application/pdf");
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable && e.total > 0) {
          setProgress(0.35 * (e.loaded / e.total), "Uploading drawing…");
        }
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) resolve();
        else reject(new Error(`R2 upload failed (HTTP ${xhr.status}). Check the bucket CORS policy.`));
      };
      xhr.onerror = () =>
        reject(new Error("R2 upload failed. Check the bucket CORS policy and the presigned URL."));
      xhr.ontimeout = () => reject(new Error("R2 upload timed out."));
      xhr.send(file);
    });
  }

  async function handleUploadResponse(res) {
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed.");
    jobId = data.job_id;
    if (data.status === "done" && data.result) {
      // Serverless hosts run the job inline and return the result with the
      // upload response, so there is nothing to poll for.
      setProgress(1, "Done");
      setSteps(99);
      render(
        {
          ...data.result,
          elapsed_seconds: data.elapsed_seconds,
          csv_url: data.csv_url,
          pdf_url: data.pdf_url,
        },
        data.pages || []
      );
      analysing = false;
      updateAnalyseHint();
      el.resultsPanel.hidden = false;
      el.analyseBtn.disabled = false;
      el.analyseLabel.textContent = "Analyse drawing";
      el.resultsPanel.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    poll();
  }

  function poll() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      try {
        const res = await fetch(`/api/job/${jobId}`);
        if (res.status === 404) {
          // The instance restarted and the in-memory job registry went with it.
          // On the free plan that usually means an out-of-memory kill.
          showError(
            "The analysis server restarted and lost this job. On the free plan " +
              "that usually means the drawing was too large for its memory. " +
              "Try a PDF with fewer pages, or run the app locally " +
              "(python main.py --serve)."
          );
          analysing = false;
          updateAnalyseHint();
          el.analyseBtn.disabled = false;
          el.analyseLabel.textContent = "Analyse drawing";
          el.progressWrap.hidden = true;
          return;
        }
        if (!res.ok) throw new Error(`Analysis server error (HTTP ${res.status}).`);
        const data = await res.json();
        if (data.status === "done") {
          setProgress(1, "Done");
          setSteps(99);
          analysing = false;
          updateAnalyseHint();
          await loadResult();
          return;
        }
        if (data.status === "error") {
          showError(data.error || "Analysis failed.");
          analysing = false;
          updateAnalyseHint();
          el.analyseBtn.disabled = false;
          el.analyseLabel.textContent = "Analyse drawing";
          return;
        }
        setProgress(data.progress || 0, data.stage || "Working…");
        updateStep(data.stage);
        poll();
      } catch (err) {
        showError("Lost connection to the analysis server.");
        analysing = false;
        updateAnalyseHint();
        el.analyseBtn.disabled = false;
        el.analyseLabel.textContent = "Analyse drawing";
      }
    }, 600);
  }

  function setProgress(pct, stage) {
    el.progressBar.style.width = `${Math.round(pct * 100)}%`;
    el.progressPct.textContent = `${Math.round(pct * 100)}%`;
    el.progressStage.textContent = stage;
  }

  function setSteps(doneIndex) {
    $$("#steps li").forEach((li, i) => {
      li.classList.toggle("done", i < doneIndex);
      li.classList.toggle("active", i === doneIndex);
    });
  }

  function updateStep(stage) {
    const map = {
      "Parsing drawing": 0,
      "Detecting scale and elements": 1,
      "Estimating quantities": 3,
      "Annotating drawings": 3,
      "Building reports": 4,
    };
    const idx = map[stage];
    if (idx === undefined) return;
    $$("#steps li").forEach((li, i) => {
      li.classList.toggle("active", i === idx);
      li.classList.toggle("done", i < idx);
    });
  }

  // ------------------------------------------------------------------ //
  // results
  // ------------------------------------------------------------------ //
  async function loadResult() {
    const res = await fetch(`/api/result/${jobId}`);
    const data = await res.json();
    if (!data.result) {
      analysing = false;
      updateAnalyseHint();
      return;
    }

    render(
      {
        ...data.result,
        elapsed_seconds: data.elapsed_seconds,
        csv_url: data.csv_url,
        pdf_url: data.pdf_url,
      },
      data.pages
    );
    el.resultsPanel.hidden = false;
    el.analyseBtn.disabled = false;
    el.analyseLabel.textContent = "Analyse drawing";
    el.resultsPanel.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function render(result, pages) {
    setFlowStep(2);
    CUR = result.currency_symbol || DEFAULT_CUR;
    CUR_DECIMALS = Number.isInteger(result.currency_decimals) ? result.currency_decimals : 0;
    const q = result.quantities || {};
    el.resultSubtitle.textContent =
      `${result.project_name} · ${result.source_file} · ${result.pages.length} page(s) analysed in ${Number(result.elapsed_seconds || 0).toFixed(1)}s`;

    // ---- tiles ------------------------------------------------------- //
    const conf = Math.round((result.confidence || 0) * 100);
    const confClass = conf >= 70 ? "ok" : conf >= 45 ? "warn" : "err";
    const marketLabel = result.market_label || result.market || "selected";
    const tiles = [
      { k: "Total estimate", v: fmtMoney(result.grand_total), s: `${marketLabel} rates`, hero: true },
      { k: "Drawing scale", v: (result.scale && result.scale.ratio) || "n/a", s: `via ${(result.scale && result.scale.method) || "n/a"}` },
      { k: "Storeys", v: result.storeys, s: "detected from notes" },
      { k: "Concrete", v: `${fmtNum(q.concrete_m3)} m³`, s: `${result.boq.filter((l) => l.category === "Concrete").length} item(s)` },
      { k: "Steel", v: `${fmtNum(q.steel_t, 3)} t`, s: `${fmtNum(q.steel_kg, 0)} kg` },
      { k: "Formwork", v: `${fmtNum(q.formwork_m2)} m²`, s: "shuttering" },
      { k: "Elements", v: q.elements || 0, s: "detected" },
      { k: "Confidence", v: `${conf}%`, s: "estimate reliability", cls: confClass },
    ];
    if (result.display_total != null && result.display_currency) {
      tiles.splice(1, 0, {
        k: `Total in ${result.display_currency}`,
        v: fmtDisplayMoney(result.display_total, result.display_currency),
        s: result.fx_rate ? `FX ${Number(result.fx_rate).toFixed(4)}` : "converted for display",
      });
    }
    el.tiles.innerHTML = tiles
      .map(
        (t) => `<div class="tile${t.hero ? " hero" : ""}">
            <div class="k">${t.k}</div>
            <div class="v ${t.cls || ""}">${t.v}</div>
            <div class="s">${t.s}</div>
          </div>`
      )
      .join("");

    // ---- warnings ----------------------------------------------------- //
    el.warningBox.innerHTML = (result.warnings || [])
      .map((w) => `<div class="alert alert-warn">${w}</div>`)
      .join("");

    // ---- BOQ ---------------------------------------------------------- //
    el.boqBody.innerHTML = (result.boq || [])
      .map(
        (l) => `<tr>
            <td><span class="cat-pill">${l.category}</span></td>
            <td>${l.item}${l.detail ? `<br><span class="muted" style="font-size:11.5px">${l.detail}</span>` : ""}</td>
            <td class="num">${fmtNum(l.quantity, l.unit === "m3" ? 2 : 2)}</td>
            <td class="muted">${l.unit}</td>
            <td class="num">${fmtMoney(l.rate)}</td>
            <td class="num"><strong>${fmtMoney(l.amount)}</strong></td>
          </tr>`
      )
      .join("") || `<tr><td colspan="6" class="muted">No priced items were derived from this drawing.</td></tr>`;

    // ---- totals -------------------------------------------------------- //
    const totals = result.totals || {};
    el.totalsBox.innerHTML =
      Object.entries(totals)
        .map(([cat, amt]) => `<div class="row"><span>${cat}</span><span class="num">${fmtMoney(amt)}</span></div>`)
        .join("") +
      `<div class="row grand"><span>Total estimate</span><span class="num">${fmtMoney(result.grand_total)}</span></div>`;

    // ---- rebar --------------------------------------------------------- //
    const rebar = result.rebar || [];
    el.rebarEmpty.hidden = rebar.length > 0;
    el.rebarBody.innerHTML = rebar
      .map(
        (r) => `<tr>
            <td><strong>Ø${r.diameter_mm}</strong></td>
            <td class="num">${fmtNum(r.total_length_m, 1)}</td>
            <td class="num">${r.count}</td>
            <td class="num">${fmtNum(r.weight_kg, 1)}</td>
            <td class="num">${fmtNum(r.weight_t, 3)}</td>
          </tr>`
      )
      .join("");

    // ---- drawings ------------------------------------------------------ //
    const pageUrls = {};
    (pages || []).forEach((p) => {
      pageUrls[p.index] = p.image_url || `/api/page/${jobId}/${p.index}`;
    });
    el.pageTabs.innerHTML = (pages || [])
      .map((p, i) => `<button class="vtab${i === 0 ? " active" : ""}" data-page="${p.index}">Page ${p.index + 1}</button>`)
      .join("");
    $$(".vtab").forEach((btn) =>
      btn.addEventListener("click", () => {
        $$(".vtab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        currentPage = parseInt(btn.dataset.page, 10);
        el.pageImage.src = pageUrls[currentPage] || `/api/page/${jobId}/${currentPage}`;
      })
    );
    if (pages && pages.length) {
      currentPage = pages[0].index;
      el.pageImage.src = pageUrls[currentPage] || `/api/page/${jobId}/${currentPage}`;
    }

    const counts = {};
    (pages || []).forEach((p) => {
      Object.entries(p.counts || {}).forEach(([k, v]) => (counts[k] = (counts[k] || 0) + v));
    });
    const palette = { rebar: "#1e1ede", column: "#d62728", beam: "#2ca02c", slab: "#ffa500", wall: "#db27dc", footing: "#008cff" };
    el.legend.innerHTML = Object.entries(counts)
      .map(([k, v]) => `<span><i style="background:${palette[k] || "#5b8cff"}"></i>${k}: ${v}</span>`)
      .join("");

    // ---- assumptions ---------------------------------------------------- //
    el.assumptionList.innerHTML = (result.assumptions || []).map((a) => `<li>${a}</li>`).join("");
    const notes = [];
    (pages || []).forEach((p) => (p.notes || []).forEach((n) => notes.push(`<strong>Page ${p.index + 1}:</strong> ${n}`)));
    el.pageNotes.innerHTML = notes.join("") || "<li class='muted'>No notes.</li>";

    // ---- downloads ------------------------------------------------------ //
    el.csvBtn.hidden = false;
    el.pdfBtn.hidden = false;
    el.csvBtn.onclick = () =>
      (window.location.href = result.csv_url || `/api/download/${jobId}/csv`);
    el.pdfBtn.onclick = () =>
      (window.location.href = result.pdf_url || `/api/download/${jobId}/pdf`);
  }

  // ------------------------------------------------------------------ //
  // tabs
  // ------------------------------------------------------------------ //
  $$(".tab").forEach((tab) =>
    tab.addEventListener("click", () => {
      $$(".tab").forEach((t) => t.classList.remove("active"));
      $$(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`#tab-${tab.dataset.tab}`).classList.add("active");
    })
  );

  el.resetBtn.addEventListener("click", () => {
    selectedFile = null;
    analysing = false;
    el.fileInput.value = "";
    el.dzFile.hidden = true;
    el.dropzone.classList.remove("has-file");
    el.dzIcon.style.display = "";
    el.dropzone.querySelector(".dz-title").textContent = "Drag & drop a PDF blueprint";
    el.dropzone.querySelector(".dz-sub").innerHTML =
      'or <span class="link">browse your files</span> &middot; max ' + LIMIT_MB + " MB";
    el.progressWrap.hidden = true;
    el.resultsPanel.hidden = true;
    el.analyseBtn.disabled = true;
    el.analyseLabel.textContent = "Analyse drawing";
    clearError();
    setFlowStep(0);
    updateAnalyseHint();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  // initial visual state
  updateAnalyseHint();
  setFlowStep(0);
})();
