/* FILE-SIFT GitHub Pages interactive enhancements */
(() => {
  const REPO = "fdossi/FILE-SIFT";
  const FALLBACK_VERSION = "v1.2.0";
  const FALLBACK_EXE_URL = `https://github.com/${REPO}/releases/latest/download/FILE-SIFT.exe`;

  const liveAnnouncer = document.getElementById("live-announcer");
  function announce(msg) {
    if (liveAnnouncer) {
      liveAnnouncer.textContent = msg;
    }
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  // --------------------------------------------------------------------------
  // 1. Live GitHub Release Metadata (with graceful static fallback)
  // --------------------------------------------------------------------------
  async function loadLatestRelease() {
    const versionEl = document.getElementById("release-version");
    const dateEl = document.getElementById("release-date");
    const sizeEl = document.getElementById("release-size");
    const downloadsEl = document.getElementById("release-downloads");
    const primaryBtn = document.getElementById("download-exe-btn");
    const topTag = document.getElementById("topbar-version");

    try {
      const resp = await fetch(`https://api.github.com/repos/${REPO}/releases/latest`, {
        headers: { Accept: "application/vnd.github+json" },
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();

      const tag = data.tag_name || FALLBACK_VERSION;
      if (versionEl) versionEl.textContent = tag;
      if (topTag) topTag.textContent = tag;

      if (data.published_at && dateEl) {
        dateEl.textContent = data.published_at.slice(0, 10);
      }

      const exeAsset = Array.isArray(data.assets)
        ? data.assets.find((a) => /\.exe$/i.test(a.name))
        : null;

      if (exeAsset) {
        if (primaryBtn && exeAsset.browser_download_url) {
          primaryBtn.href = exeAsset.browser_download_url;
        }
        if (sizeEl && exeAsset.size) {
          sizeEl.textContent = formatBytes(exeAsset.size);
        }
        if (downloadsEl && typeof exeAsset.download_count === "number") {
          downloadsEl.textContent = exeAsset.download_count.toLocaleString();
        }
      }
    } catch (_err) {
      // Keep clean static fallback values when offline or rate-limited
      if (versionEl && !versionEl.textContent) versionEl.textContent = FALLBACK_VERSION;
      if (primaryBtn && !primaryBtn.href) primaryBtn.href = FALLBACK_EXE_URL;
    }
  }

  // --------------------------------------------------------------------------
  // 2. Copy-to-Clipboard Buttons
  // --------------------------------------------------------------------------
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetId = btn.getAttribute("data-copy-target");
      const codeEl = targetId ? document.getElementById(targetId) : null;
      if (!codeEl) return;
      const text = codeEl.textContent.trim();
      try {
        await navigator.clipboard.writeText(text);
        const orig = btn.textContent;
        btn.textContent = "COPIED";
        announce(`Copied command: ${text}`);
        setTimeout(() => {
          btn.textContent = orig;
        }, 1600);
      } catch (_err) {
        announce("Clipboard unavailable; select and copy the command manually.");
      }
    });
  });

  // --------------------------------------------------------------------------
  // 3. Interactive COBOL TUI Simulator Tabs
  // --------------------------------------------------------------------------
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

  function activateTab(tab) {
    tabs.forEach((t) => {
      const selected = t === tab;
      t.setAttribute("aria-selected", selected ? "true" : "false");
      t.tabIndex = selected ? 0 : -1;
    });
    const panelId = tab.getAttribute("aria-controls");
    panels.forEach((p) => {
      p.hidden = p.id !== panelId;
    });
  }

  tabs.forEach((tab, idx) => {
    tab.addEventListener("click", () => activateTab(tab));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") {
        e.preventDefault();
        const next = tabs[(idx + 1) % tabs.length];
        activateTab(next);
        next.focus();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
        activateTab(prev);
        prev.focus();
      }
    });
  });

  // Interactive [KEEP ] / [TRASH] row toggling in DUP-REVIEW-MAP
  function recalcReclaimable() {
    let keepCount = 0;
    let trashCount = 0;
    let reclaimBytes = 0;
    document.querySelectorAll(".tui-row").forEach((row) => {
      const action = row.getAttribute("data-action");
      const sizeBytes = Number(row.getAttribute("data-bytes") || "0");
      if (action === "TRASH") {
        trashCount += 1;
        reclaimBytes += sizeBytes;
      } else {
        keepCount += 1;
      }
    });
    const summaryEl = document.getElementById("tui-reclaim-summary");
    if (summaryEl) {
      summaryEl.textContent = `KEEP:${keepCount} TRASH:${trashCount} | RECLAIM: ${formatBytes(reclaimBytes)}`;
    }
  }

  document.querySelectorAll(".tui-row-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const row = btn.closest(".tui-row");
      if (!row) return;
      const isTrash = row.getAttribute("data-action") === "TRASH";
      const nextAction = isTrash ? "KEEP" : "TRASH";
      row.setAttribute("data-action", nextAction);
      row.classList.toggle("is-trash", nextAction === "TRASH");
      row.classList.toggle("is-keep", nextAction === "KEEP");
      btn.classList.toggle("trash", nextAction === "TRASH");
      btn.classList.toggle("keep", nextAction === "KEEP");
      btn.textContent = nextAction === "KEEP" ? "[KEEP ]" : "[TRASH]";
      btn.setAttribute("aria-pressed", nextAction === "TRASH" ? "true" : "false");

      const fname = row.getAttribute("data-name") || "file";
      const msgEl = document.getElementById("tui-status-msg");
      if (msgEl) msgEl.textContent = `MSG: UPDATED ${fname} -> [${nextAction}]`;
      recalcReclaimable();
      announce(`${fname} marked ${nextAction}`);
    });
  });
  recalcReclaimable();

  // Interactive F10 Safe-Trash Progress Demo
  const demoFiles = [
    { name: "smith_2024_accepted_manuscript.pdf", bytes: 2_840_000 },
    { name: "coastal_hydrology_jstor_cover.pdf", bytes: 4_120_000 },
    { name: "architecture_notes_v1_backup.mdx", bytes: 184_000 },
    { name: "pipeline_config_copy.yaml", bytes: 42_000 },
    { name: "conference_recording_dup.webm", bytes: 38_400_000 },
  ];
  const totalDemoBytes = demoFiles.reduce((acc, f) => acc + f.bytes, 0);
  let demoStep = 3;
  let demoTimer = null;

  function renderProgressBar(curr, total, width = 32) {
    const ratio = total > 0 ? Math.max(0, Math.min(1, curr / total)) : 0;
    const filled = Math.round(ratio * width);
    return `[${"#".repeat(filled)}${"-".repeat(width - filled)}] ${(ratio * 100).toFixed(1).padStart(5, " ")}%`;
  }

  function renderProgressDemo() {
    const barEl = document.getElementById("sim-progress-bar");
    const statusEl = document.getElementById("sim-progress-status");
    const reclaimedEl = document.getElementById("sim-progress-reclaimed");
    const currentEl = document.getElementById("sim-progress-current");
    const footerEl = document.getElementById("sim-progress-footer");

    const reclaimed = demoFiles.slice(0, demoStep).reduce((acc, f) => acc + f.bytes, 0);
    const currentName =
      demoStep < demoFiles.length
        ? demoFiles[demoStep].name
        : demoFiles[demoFiles.length - 1].name;

    if (barEl) barEl.textContent = `PROGRESS : ${renderProgressBar(demoStep, demoFiles.length)}`;
    if (statusEl) {
      statusEl.textContent = `STATUS   : ${demoStep}/${demoFiles.length} PROCESSED | TRASHED: ${demoStep} | ERR: 0`;
    }
    if (reclaimedEl) {
      reclaimedEl.textContent = `RECLAIMED: ${formatBytes(reclaimed)} / ${formatBytes(totalDemoBytes)}`;
    }
    if (currentEl) currentEl.textContent = `CURRENT  : ${currentName}`;
    if (footerEl) {
      footerEl.textContent =
        demoStep >= demoFiles.length
          ? "JOB COMPLETE: ALL DUPLICATES SAFELY MOVED TO OS RECYCLE BIN / TRASH"
          : "WORKING... MOVING DUPLICATES TO OS RECYCLE BIN / TRASH";
    }
  }

  const replayBtn = document.getElementById("sim-replay-btn");
  const stepBtn = document.getElementById("sim-step-btn");

  if (replayBtn) {
    replayBtn.addEventListener("click", () => {
      if (demoTimer) clearInterval(demoTimer);
      demoStep = 0;
      renderProgressDemo();
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (reduced) {
        demoStep = demoFiles.length;
        renderProgressDemo();
        return;
      }
      demoTimer = setInterval(() => {
        demoStep += 1;
        renderProgressDemo();
        if (demoStep >= demoFiles.length) {
          clearInterval(demoTimer);
          demoTimer = null;
        }
      }, 650);
    });
  }

  if (stepBtn) {
    stepBtn.addEventListener("click", () => {
      if (demoTimer) {
        clearInterval(demoTimer);
        demoTimer = null;
      }
      demoStep = (demoStep + 1) % (demoFiles.length + 1);
      renderProgressDemo();
    });
  }
  renderProgressDemo();

  // --------------------------------------------------------------------------
  // 4. Supported Formats Category Filter
  // --------------------------------------------------------------------------
  const filterBtns = Array.from(document.querySelectorAll(".filter-pill"));
  const formatCards = Array.from(document.querySelectorAll(".format-card"));

  filterBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      const cat = btn.getAttribute("data-filter") || "ALL";
      filterBtns.forEach((b) => b.setAttribute("aria-pressed", b === btn ? "true" : "false"));
      formatCards.forEach((card) => {
        const cardCat = card.getAttribute("data-cat");
        card.hidden = cat !== "ALL" && cardCat !== cat;
      });
      announce(`Showing ${cat === "ALL" ? "all 8" : cat} file categories`);
    });
  });

  loadLatestRelease();
})();
