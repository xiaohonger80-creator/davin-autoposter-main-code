/* Autoposter dashboard — plain local JS, zero build step, textContent only. */
(() => {
  "use strict";

  const state = {
    lang: "en",
    dict: {},
    appState: null,
    posts: [],
    actionNeeded: [],
    fbPages: [],
    analytics: null,
    analysisFilter: "all",
    fbSearch: "",
    scheduleMode: "list",
    statusFilter: "all",
    queueSearch: "",
    queuePlatform: "all",
    showArchived: false,
    archivedIds: new Set(),
    expandedTargets: new Set(),
    expandedPosts: new Set(),
    autoOpenedPosts: new Set(),
    formKey: newKey(),
    submitting: false,
    batchSubmitting: false,
    pollTimer: null,
  };

  function newKey() {
    const arr = new Uint8Array(12);
    crypto.getRandomValues(arr);
    return "ui-" + Array.from(arr, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function t(key, vars) {
    let text = state.dict[key] || key;
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        text = text.replaceAll(`{${k}}`, String(v));
      }
    }
    return text;
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else if (k === "disabled") node.disabled = Boolean(v);
        else node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function formatBytes(bytes) {
    const mib = bytes / (1024 * 1024);
    return `${mib.toFixed(1)} MiB`;
  }

  function buildAvatar(accountId, platform, displayName, small = false) {
    const wrap = el("span", { class: small ? "avatar-wrap sm" : "avatar-wrap" });
    const text = String(displayName || platform || "?").trim();
    const initial = text ? Array.from(text)[0].toUpperCase() : "?";
    const colors = ["#2563eb", "#0d9488", "#7c3aed", "#d97706", "#e11d48", "#0284c7"];
    let hash = 0;
    for (let i = 0; i < text.length; i += 1) hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
    wrap.style.background = colors[hash % colors.length];
    wrap.append(el("span", null, initial));
    if (platform === "facebook" && accountId) {
      const img = el("img", {
        class: "avatar-img",
        src: `/api/accounts/${encodeURIComponent(accountId)}/avatar`,
        alt: "",
      });
      img.addEventListener("error", () => img.remove());
      wrap.append(img);
    }
    return wrap;
  }

  function updateFbSelectedBadge() {
    const badge = document.getElementById("fb-selected-pill");
    if (!badge) return;
    const count = document.querySelectorAll("#fb-batch-pages .fbp-enabled:checked").length;
    badge.textContent = t("fb.selected_count", { n: count });
  }

  function updateNewFbBadge() {
    const badge = document.getElementById("new-fb-count");
    if (!badge) return;
    const count = document.querySelectorAll("#f-fb-pages-list .nfp-enabled:checked").length;
    badge.textContent = t("fb.selected_count", { n: count });
  }

  function renderNewPostFbPages() {
    const wrap = document.getElementById("f-fb-pages-list");
    if (!wrap) return;
    const prev = {};
    for (const card of wrap.querySelectorAll(".fb-page-card")) {
      prev[card.dataset.pageId] = {
        enabled: card.querySelector(".nfp-enabled").checked,
        video_path: card.querySelector(".nfp-video").value,
        title: card.querySelector(".nfp-title").value,
        desc: card.querySelector(".nfp-desc").value,
        tags: card.querySelector(".nfp-tags").value,
        capFile: card.querySelector(".nfp-desc").dataset.captionFilename || "",
        capPath: card.querySelector(".nfp-desc").dataset.captionPath || "",
      };
    }
    clear(wrap);
    if (!state.fbPages.length) {
      wrap.append(el("p", { class: "muted" }, t("fb.batch_no_pages")));
      updateNewFbBadge();
      return;
    }
    for (const page of state.fbPages) {
      const saved = prev[page.external_id] || {};
      const card = el("div", { class: saved.enabled ? "fb-page-card active" : "fb-page-card" });
      card.dataset.pageId = page.external_id;

      const head = el("label", { class: "inline-check account-head" });
      const chk = el("input", { type: "checkbox", class: "nfp-enabled" });
      chk.checked = Boolean(saved.enabled);
      chk.addEventListener("change", () => {
        card.classList.toggle("active", chk.checked);
        updateNewFbBadge();
      });
      const meta = el("span", null);
      meta.append(
        el("strong", null, page.display_name),
        el("div", { class: "meta-line" }, `ID: ${page.external_id}`)
      );
      head.append(chk, buildAvatar(page.id, "facebook", page.display_name, true), meta);
      card.append(head);

      const grid = el("div", { class: "form-grid" });
      const vLbl = el("label", { class: "full" });
      const vHead = el("div", { class: "field-head" });
      const vIn = el("input", { type: "text", class: "nfp-video", placeholder: "E:\\videos\\custom.mp4" });
      const vBrowse = el("button", { type: "button", class: "txt-btn" }, t("new.browse_short"));
      vHead.append(el("span", null, t("new.fb_custom_video")), vBrowse);
      vLbl.append(vHead, vIn);
      vIn.value = saved.video_path || "";
      vLbl.append(vIn);

      const tLbl = el("label", null, t("new.fb_custom_title"));
      const tIn = el("input", { type: "text", class: "nfp-title" });
      tIn.value = saved.title || "";
      tLbl.append(tIn);

      const gLbl = el("label", null, t("new.fb_custom_tags"));
      const gIn = el("input", { type: "text", class: "nfp-tags", placeholder: "ខ្មែរ, reels" });
      gIn.value = saved.tags || "";
      gLbl.append(gIn);

      const dLbl = el("label", { class: "full" });
      const dHead = el("div", { class: "field-head" });
      const dIn = el("textarea", { rows: "2", class: "nfp-desc" });
      dIn.value = saved.desc || "";
      if (saved.capFile) dIn.dataset.captionFilename = saved.capFile;
      if (saved.capPath) dIn.dataset.captionPath = saved.capPath;
      const txtBtn = el("button", { type: "button", class: "txt-btn" }, t("new.load_txt"));
      txtBtn.addEventListener("click", (ev) => {
        ev.preventDefault();
        pickTxtIntoTextarea(dIn);
      });
      vBrowse.addEventListener("click", (ev) => {
        ev.preventDefault();
        pickVideoIntoInput(vIn, { titleInput: tIn, descInput: dIn, tagsInput: gIn });
      });
      dHead.append(el("span", null, t("new.fb_custom_caption")), txtBtn);
      dLbl.append(dHead, dIn);

      grid.append(vLbl, tLbl, gLbl, dLbl);
      card.append(grid);
      wrap.append(card);
    }
    updateNewFbBadge();
  }

  function formatNum(n) {
    return Number(n || 0).toLocaleString();
  }

  async function pickVideoIntoInput(inputEl, opts = {}) {
    try {
      const res = await api("/api/studio/pick-file", {
        method: "POST",
        body: JSON.stringify({ kind: "video", initial_dir: inputEl.value.trim() }),
      });
      if (res.cancelled || !res.path) return;
      inputEl.value = res.path;
      inputEl.dispatchEvent(new Event("input", { bubbles: true }));
      if (opts.clearFileInput) opts.clearFileInput.value = "";
      const stem = (res.filename || "").replace(/\.[^.]+$/, "");
      if (opts.titleInput && !opts.titleInput.value.trim() && stem) {
        opts.titleInput.value = stem;
        opts.titleInput.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (res.auto_caption && opts.descInput) {
        const ac = res.auto_caption;
        opts.descInput.value = ac.description || "";
        opts.descInput.dataset.captionFilename = ac.filename || "";
        opts.descInput.dataset.captionPath = ac.path || "";
        opts.descInput.dispatchEvent(new Event("input", { bubbles: true }));
        if (opts.tagsInput && ac.hashtags && ac.hashtags.length && !opts.tagsInput.value.trim()) {
          opts.tagsInput.value = ac.hashtags.join(", ");
        }
        if (opts.commentInput && ac.first_comment && !opts.commentInput.value.trim()) {
          opts.commentInput.value = ac.first_comment;
        }
        showToast(
          `${t("new.video_picked", { name: res.filename })} · ${t("new.txt_loaded_automove", { name: ac.filename, n: opts.descInput.value.length })}`
        );
      } else {
        showToast(t("new.video_picked", { name: res.filename || res.path }));
      }
    } catch (err) {
      showToast(err.message || "Could not open file dialog.", true);
    }
  }

  async function pickTxtIntoTextarea(textarea) {
    // Try native OS picker FIRST so we get the REAL Windows path for Auto-Move to Posted/.
    try {
      const res = await api("/api/studio/pick-file", {
        method: "POST",
        body: JSON.stringify({
          kind: "txt",
          initial_dir: textarea.dataset.captionPath || document.getElementById("f-video-path")?.value.trim() || "",
        }),
      });
      if (res.cancelled) return;
      if (res.path) {
        textarea.value = res.description || "";
        textarea.dataset.captionFilename = res.filename || "";
        textarea.dataset.captionPath = res.path;
        let extraMsg = "";
        if (textarea.id === "f-desc") {
          if (res.first_comment) {
            const fc = document.getElementById("f-fb-comment");
            if (fc && !fc.value.trim()) {
              fc.value = res.first_comment;
              extraMsg += " · Pinned Comment split!";
            }
          }
          if (res.hashtags && res.hashtags.length) {
            const hi = document.getElementById("f-hashtags");
            if (hi && !hi.value.trim()) hi.value = res.hashtags.join(", ");
          }
        }
        if (res.removed_duplicates > 0) {
          extraMsg += ` · removed ${res.removed_duplicates} dup line(s)`;
        }
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
        showToast(t("new.txt_loaded_automove", { name: res.filename, n: textarea.value.length }) + extraMsg);
        return;
      }
    } catch {
      /* Fallback to browser <input type="file"> when native picker is unavailable (e.g. headless). */
    }
    const picker = el("input", { type: "file", accept: ".txt,text/plain" });
    picker.addEventListener("change", async () => {
      const file = picker.files && picker.files[0];
      if (!file) return;
      try {
        const raw = await file.text();
        let cleaned = raw.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").trim();
        let extraMsg = "";
        try {
          const parsed = await api("/api/studio/parse-caption", {
            method: "POST",
            body: JSON.stringify({ text: raw }),
          });
          cleaned = parsed.description || cleaned;
          if (textarea.id === "f-desc") {
            if (parsed.first_comment) {
              const fc = document.getElementById("f-fb-comment");
              if (fc && !fc.value.trim()) {
                fc.value = parsed.first_comment;
                extraMsg += " · Pinned Comment split!";
              }
            }
            if (parsed.hashtags && parsed.hashtags.length) {
              const hi = document.getElementById("f-hashtags");
              if (hi && !hi.value.trim()) hi.value = parsed.hashtags.join(", ");
            }
          }
          if (parsed.removed_duplicates > 0) {
            extraMsg += ` · removed ${parsed.removed_duplicates} dup line(s)`;
          }
        } catch { /* fallback to raw cleaned */ }
        textarea.value = cleaned;
        textarea.dataset.captionFilename = file.name;
        delete textarea.dataset.captionPath;
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
        showToast(t("new.txt_loaded", { name: file.name, n: textarea.value.length }) + extraMsg);
      } catch (err) {
        showToast(err.message || "Could not read .txt file.", true);
      }
    });
    picker.click();
  }

  function showToast(msg, isError = false) {
    const box = document.getElementById("toast");
    box.textContent = msg;
    box.className = isError ? "toast error" : "toast";
    setTimeout(() => box.classList.add("hidden"), 6000);
  }

  async function api(path, options = {}) {
    const headers = Object.assign({ "X-Autoposter": "1" }, options.headers || {});
    if (options.body && typeof options.body === "string" && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function utf8Bytes(str) {
    return new TextEncoder().encode(str).length;
  }

  function updateCounters() {
    const title = document.getElementById("f-yt-title").value || document.getElementById("f-title").value;
    const desc = document.getElementById("f-yt-desc").value || document.getElementById("f-desc").value;
    const tt = document.getElementById("f-tt-caption").value || document.getElementById("f-title").value;
    const ytTitleNode = document.getElementById("c-yt-title");
    const ytDescNode = document.getElementById("c-yt-desc");
    const ttNode = document.getElementById("c-tt-caption");
    const descBytes = utf8Bytes(desc);
    ytTitleNode.textContent = t("new.counter_yt_title", { n: title.length });
    ytTitleNode.className = title.length > 100 ? "counter over" : "counter";
    ytDescNode.textContent = t("new.counter_yt_desc", { b: descBytes, c: desc.length });
    ytDescNode.className = descBytes > 5000 ? "counter over" : "counter";
    ttNode.textContent = t("new.counter_tt_caption", { u: tt.length });
    ttNode.className = tt.length > 2200 ? "counter over" : "counter";
  }

  function applyTranslations() {
    document.documentElement.lang = state.lang;
    document.getElementById("brand-title").textContent = t("app.title");
    document.getElementById("brand-subtitle").textContent = t("app.subtitle");

    const navLabels = {
      overview: "nav.overview",
      queue: "nav.queue",
      new: "nav.new_post",
      "fb-batch": "nav.fb_pages",
      studio: "nav.studio",
      schedule: "nav.schedule",
      analysis: "nav.analysis",
      accounts: "nav.accounts",
      logs: "nav.logs",
      settings: "nav.settings",
    };
    for (const btn of document.querySelectorAll("#main-nav button")) {
      btn.textContent = t(navLabels[btn.dataset.view]);
    }
    document.getElementById("h-action-needed").textContent = t("queue.action_needed");
    document.getElementById("h-all-posts").textContent = t("queue.all_posts");
    document.getElementById("h-new-post").textContent = t("nav.new_post");
    document.getElementById("h-schedule").textContent = t("nav.schedule");
    document.getElementById("h-accounts").textContent = t("accounts.title");
    document.getElementById("h-logs").textContent = t("logs.title");
    document.getElementById("h-settings").textContent = t("settings.title");
    document.getElementById("btn-preview").textContent = t("new.preview");
    document.getElementById("btn-submit").textContent = t("new.submit");
    document.getElementById("btn-sched-month").textContent = t("schedule.month");
    document.getElementById("btn-sched-list").textContent = t("schedule.list");
    document.getElementById("btn-refresh-logs").textContent = t("logs.refresh");

    for (const node of document.querySelectorAll("[data-i18n]")) {
      node.textContent = t(node.dataset.i18n);
    }
    const fbSearch = document.getElementById("fb-search");
    if (fbSearch) fbSearch.placeholder = t("fb.search_pages");
    renderBanner();
    updateCounters();
    renderFbBatchForm();
    renderNewPostFbPages();
    if (state.analytics) {
      renderOverview();
      renderAnalysis();
    }
  }

  function renderBanner() {
    const banner = document.getElementById("mode-banner");
    const bannerText = document.getElementById("mode-banner-text");
    const badge = document.getElementById("sidebar-mode-badge");
    if (!state.appState) return;
    const isSafe = Boolean(state.appState.safe_mode);
    const hideSafe = isSafe && localStorage.getItem("hideModeBanner") === "1";

    if (isSafe) {
      banner.className = hideSafe ? "banner safe hidden" : "banner safe";
      bannerText.textContent = state.appState.safe_mode_lock
        ? t("banner.safe_mode_locked")
        : t("banner.safe_mode");
      badge.className = hideSafe ? "mode-badge safe" : "mode-badge safe hidden";
      badge.textContent = state.appState.safe_mode_lock ? "SAFE MODE (LOCKED)" : "SAFE MODE";
    } else {
      banner.className = "banner prod";
      bannerText.textContent = t("banner.production");
      badge.className = "mode-badge prod hidden";
    }
    document.body.classList.toggle("banner-hidden", hideSafe);
    const p = state.appState.profile;
    const chip = document.getElementById("profile-chip");
    chip.textContent = `${p.name} | ${p.ram_gib} GiB | ${p.cores} cores | ${p.chunk_size_mb} MiB`;
    document.getElementById("settings-profile").textContent =
      `Profile: ${p.name} | Concurrency: ${p.max_concurrent_uploads} | Chunk: ${p.chunk_size_mb} MiB | ffmpeg: ${p.ffmpeg_mode}`;
  }

  function buildTargetActions(target) {
    const row = el("div", { class: "btn-row" });
    const run = async (fn) => {
      try {
        await fn();
        await loadPosts();
      } catch (err) {
        showToast(err.message, true);
      }
    };
    if (target.pause_reason === "tiktok_finish_in_app") {
      const cap = (target.options && target.options.caption) || "";
      const copyBtn = el("button", { type: "button", class: "secondary" }, t("queue.copy_caption"));
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(cap);
          copyBtn.textContent = t("queue.copied");
        } catch {
          showToast(cap);
        }
      });
      const postedBtn = el("button", { type: "button", class: "primary" }, t("queue.i_posted_it"));
      postedBtn.addEventListener("click", () =>
        run(() =>
          api(`/api/targets/${target.id}/confirm`, {
            method: "POST",
            body: JSON.stringify({ mark_published: true }),
          })
        )
      );
      row.append(copyBtn, postedBtn);
    } else if (target.status === "paused_user_action") {
      const btn = el("button", { type: "button", class: "primary" }, t("queue.confirm"));
      btn.addEventListener("click", () =>
        run(() =>
          api(`/api/targets/${target.id}/confirm`, {
            method: "POST",
            body: JSON.stringify({ mark_published: false }),
          })
        )
      );
      row.append(btn);
    }
    if (target.status === "needs_review") {
      const liveBtn = el("button", { type: "button", class: "primary" }, t("queue.resolve_live"));
      liveBtn.addEventListener("click", () =>
        run(async () => {
          const url = prompt("URL (optional):") || null;
          await api(`/api/targets/${target.id}/resolve`, {
            method: "POST",
            body: JSON.stringify({ action: "live", live_url: url }),
          });
        })
      );
      const repBtn = el("button", { type: "button", class: "secondary" }, t("queue.resolve_repost"));
      repBtn.addEventListener("click", () =>
        run(() =>
          api(`/api/targets/${target.id}/resolve`, {
            method: "POST",
            body: JSON.stringify({ action: "repost" }),
          })
        )
      );
      const skBtn = el("button", { type: "button", class: "danger" }, t("queue.resolve_skip"));
      skBtn.addEventListener("click", () =>
        run(() =>
          api(`/api/targets/${target.id}/resolve`, {
            method: "POST",
            body: JSON.stringify({ action: "skip" }),
          })
        )
      );
      row.append(liveBtn, repBtn, skBtn);
    }
    if (target.status === "failed") {
      const rBtn = el("button", { type: "button", class: "primary" }, t("queue.retry"));
      rBtn.addEventListener("click", () =>
        run(() => api(`/api/targets/${target.id}/retry`, { method: "POST" }))
      );
      row.append(rBtn);
    }
    if (target.status === "skipped") {
      const qBtn = el("button", { type: "button", class: "primary" }, t("queue.requeue_one"));
      qBtn.addEventListener("click", () =>
        run(async () => {
          await api(`/api/targets/${target.id}/requeue`, { method: "POST" });
          showToast("Re-queued!");
        })
      );
      row.append(qBtn);
    }
    if (["draft", "queued", "paused_user_action", "failed"].includes(target.status)) {
      const cBtn = el("button", { type: "button", class: "secondary" }, t("queue.cancel"));
      cBtn.addEventListener("click", () =>
        run(() => api(`/api/targets/${target.id}/cancel`, { method: "POST" }))
      );
      row.append(cBtn);
    }
    if (["skipped", "failed"].includes(target.status) && target.commit_state !== "sent") {
      const delBtn = el(
        "button",
        { type: "button", class: "secondary danger-outline" },
        t("queue.clear_one")
      );
      delBtn.addEventListener("click", async () => {
        if (!confirm(t("queue.clear_confirm_one"))) return;
        try {
          const res = await api(`/api/targets/${target.id}/clear`, { method: "POST" });
          showToast(
            t("queue.clear_done", { t: res.deleted_targets || 0, p: res.deleted_posts || 0 })
          );
          await loadPosts();
          loadAnalytics().catch(() => {});
        } catch (err) {
          showToast(err.message, true);
        }
      });
      row.append(delBtn);
    }
    return row;
  }

  function appendOpenLink(container, url) {
    if (!url) return;
    let href = String(url).trim();
    if (href.startsWith("/")) href = `https://www.facebook.com${href}`;
    if (!href.startsWith("https://") && !href.startsWith("http://")) return;
    const link = el(
      "a",
      { class: "open-link", href, target: "_blank", rel: "noopener noreferrer" },
      t("queue.open_link")
    );
    container.append(link);
  }

  function targetMatchesFilter(status, filter) {
    if (filter === "all") return true;
    if (filter === "queued") return status === "queued" || status === "draft";
    if (filter === "working") {
      return status === "validating" || status === "uploading" || status === "processing";
    }
    if (filter === "action") {
      return status === "paused_user_action" || status === "needs_review";
    }
    return status === filter;
  }

  function renderWorkSummary() {
    const wrap = document.getElementById("work-summary");
    if (!wrap) return;
    clear(wrap);
    const counts = {
      all: 0,
      queued: 0,
      working: 0,
      action: 0,
      published: 0,
      failed: 0,
      skipped: 0,
    };
    for (const detail of state.posts) {
      for (const tgt of detail.targets) {
        counts.all += 1;
        if (tgt.status === "queued" || tgt.status === "draft") counts.queued += 1;
        else if (["validating", "uploading", "processing"].includes(tgt.status)) counts.working += 1;
        else if (["paused_user_action", "needs_review"].includes(tgt.status)) counts.action += 1;
        else if (tgt.status === "published") counts.published += 1;
        else if (tgt.status === "failed") counts.failed += 1;
        else if (tgt.status === "skipped") counts.skipped += 1;
      }
    }
    const defs = [
      ["all", "work.all", ""],
      ["queued", "work.queued", ""],
      ["working", "work.working", "working"],
      ["action", "work.action", "warn"],
      ["published", "work.published", "ok"],
      ["failed", "work.failed", "danger"],
      ["skipped", "work.skipped", ""],
    ];
    for (const [key, labelKey, tone] of defs) {
      const cls = ["stat-card", tone, state.statusFilter === key ? "active" : ""]
        .filter(Boolean)
        .join(" ");
      const card = el("button", { type: "button", class: cls });
      card.append(
        el("span", { class: "stat-num" }, String(counts[key])),
        el("span", { class: "stat-label" }, t(labelKey))
      );
      card.addEventListener("click", () => {
        state.statusFilter = key;
        renderQueue();
      });
      wrap.append(card);
    }
  }

  function buildStepper(status, events) {
    const steps = [
      ["queued", t("work.step_queued")],
      ["validating", t("work.step_validating")],
      ["uploading", t("work.step_uploading")],
      ["processing", t("work.step_processing")],
      ["published", t("work.step_done")],
    ];
    const bar = el("div", { class: "stepper" });
    const order = { draft: 0, queued: 0, validating: 1, uploading: 2, processing: 3, published: 4 };
    const idx = Object.prototype.hasOwnProperty.call(order, status) ? order[status] : -1;

    let failIdx = 2;
    if (status === "failed" && Array.isArray(events)) {
      for (let e = events.length - 1; e >= 0; e -= 1) {
        if (events[e].to_status === "failed" && events[e].from_status) {
          const fi = order[events[e].from_status];
          if (fi !== undefined) {
            failIdx = fi;
            break;
          }
        }
      }
    }

    for (let i = 0; i < steps.length; i += 1) {
      let cls = "step";
      let prefix = "";
      if (status === "published") {
        cls = "step done";
        prefix = "✓ ";
      } else if (status === "skipped") {
        cls = "step skipped";
      } else if (status === "failed") {
        if (i < failIdx) {
          cls = "step done";
          prefix = "✓ ";
        } else if (i === failIdx) {
          cls = "step failed";
          prefix = "✕ ";
        }
      } else if (status === "paused_user_action" || status === "needs_review") {
        if (i < 3) {
          cls = "step done";
          prefix = "✓ ";
        } else if (i === 3) {
          cls = "step paused";
          prefix = "⏸ ";
        }
      } else if (idx >= 0) {
        if (i < idx) {
          cls = "step done";
          prefix = "✓ ";
        } else if (i === idx) {
          cls = "step current";
          prefix = "● ";
        }
      }
      bar.append(el("span", { class: cls }, `${prefix}${steps[i][1]}`));
    }
    return bar;
  }

  function buildTimeline(target, events) {
    const box = el("div", { class: "timeline" });
    const meta = el("div", { class: "timeline-meta" });
    meta.append(
      el("span", null, t("work.commit_label", { state: target.commit_state || "none" })),
      el("span", null, t("work.retries_label", { n: target.retry_count || 0 }))
    );
    if (target.platform_post_id) {
      meta.append(el("span", null, t("work.id_label", { id: target.platform_post_id })));
    }
    box.append(meta);
    if (target.last_error) {
      box.append(el("div", { class: "timeline-row" }, `${t("common.error")}: ${target.last_error}`));
    }
    for (const ev of events) {
      const fromS = ev.from_status || "-";
      const toS = ev.to_status || "-";
      box.append(
        el("div", { class: "timeline-row" }, `${ev.at} [${fromS} → ${toS}] ${ev.message}`)
      );
    }
    return box;
  }

  function renderQueue() {
    renderWorkSummary();
    const actionList = document.getElementById("action-needed-list");
    const actionWrap = document.getElementById("action-needed-wrap");
    clear(actionList);
    if (!state.actionNeeded.length) {
      actionWrap.classList.add("hidden");
    } else {
      actionWrap.classList.remove("hidden");
      for (const target of state.actionNeeded) {
        const box = el("div", { class: "post-row" });
        const reason = target.pause_reason ? t(`pause.${target.pause_reason}`) : t("status.needs_review");
        const heading = target.account_name
          ? `${target.platform.toUpperCase()} (${target.account_name}) — ${reason}`
          : `${target.platform.toUpperCase()} — ${reason}`;
        box.append(
          el("div", { class: "post-title" }, heading),
          el("div", { class: "meta-line" }, target.post_title || target.last_error || target.id)
        );
        if (target.pause_reason === "tiktok_finish_in_app" && target.options && target.options.caption) {
          box.append(el("div", { class: "caption-preview" }, target.options.caption));
        }
        if (target.last_error) {
          box.append(el("div", { class: "meta-line" }, target.last_error));
        }
        box.append(buildTargetActions(target));
        actionList.append(box);
      }
    }

    const queueList = document.getElementById("queue-list");
    clear(queueList);
    const qLow = (state.queueSearch || "").toLowerCase();
    const filteredPosts = state.posts.filter((detail) => {
      const isArch = state.archivedIds.has(detail.post.id);
      if (isArch && !state.showArchived) return false;
      if (!detail.targets.some((tgt) => targetMatchesFilter(tgt.status, state.statusFilter))) {
        return false;
      }
      if (
        state.queuePlatform !== "all" &&
        !detail.targets.some((tgt) => tgt.platform === state.queuePlatform)
      ) {
        return false;
      }
      if (qLow) {
        const hay = [
          detail.post.title || "",
          detail.post.video_path || "",
          ...detail.targets.map((x) => `${x.platform} ${x.account_name || ""}`),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(qLow)) return false;
      }
      return true;
    });
    if (!state.posts.length) {
      queueList.append(el("p", { class: "muted" }, t("queue.empty")));
      return;
    }
    if (!filteredPosts.length) {
      queueList.append(el("p", { class: "muted" }, t("work.no_match")));
      return;
    }

    let hasActive = false;
    for (const detail of filteredPosts) {
      const p = detail.post;
      const eventsMap = detail.events_by_target || {};
      const visibleTargets = detail.targets.filter((tgt) =>
        targetMatchesFilter(tgt.status, state.statusFilter)
      );
      const needsAttention = visibleTargets.some((tgt) =>
        ["validating", "uploading", "processing", "paused_user_action", "needs_review", "failed"].includes(
          tgt.status
        )
      );
      if (needsAttention && !state.autoOpenedPosts.has(p.id)) {
        state.autoOpenedPosts.add(p.id);
        state.expandedPosts.add(p.id);
      }
      if (visibleTargets.some((tgt) => ["validating", "uploading", "processing"].includes(tgt.status))) {
        hasActive = true;
      }

      const isPostOpen = state.expandedPosts.has(p.id);
      const box = el("div", { class: isPostOpen ? "post-row open" : "post-row" });

      // Clickable dropdown header (title + compact summary pills)
      const toggle = el("button", {
        type: "button",
        class: "post-toggle",
        "aria-expanded": String(isPostOpen),
      });
      const left = el("div", { class: "post-toggle-left" });
      const titleWrap = el("div", null);
      titleWrap.append(
        el("div", { class: "post-title" }, p.title),
        el("div", { class: "meta-line" }, `${p.scheduled_at || "ASAP"} | ${formatBytes(p.video_size)}`)
      );
      left.append(el("span", { class: "post-chevron" }, "▸"), titleWrap);

      const summary = el("div", { class: "post-summary-pills" });
      const counts = {};
      for (const tgt of visibleTargets) {
        counts[tgt.status] = (counts[tgt.status] || 0) + 1;
      }
      const total = visibleTargets.length;
      if (counts.published === total && total > 0) {
        summary.append(el("span", { class: "pill published" }, `${total}/${total} ${t("status.published")}`));
      } else {
        for (const [st, cnt] of Object.entries(counts)) {
          summary.append(el("span", { class: `pill ${st}` }, `${cnt} ${t(`status.${st}`)}`));
        }
      }
      toggle.append(left, summary);
      toggle.addEventListener("click", () => {
        if (state.expandedPosts.has(p.id)) state.expandedPosts.delete(p.id);
        else state.expandedPosts.add(p.id);
        renderQueue();
      });
      const canClearPost =
        detail.targets.length > 0 &&
        detail.targets.every(
          (tgt) =>
            (tgt.status === "skipped" || tgt.status === "failed") && tgt.commit_state !== "sent"
        );
      if (canClearPost) {
        const headerRow = el("div", { class: "post-header-row" });
        const clearPostBtn = el(
          "button",
          { type: "button", class: "btn-clear-mini" },
          t("queue.clear_one")
        );
        clearPostBtn.addEventListener("click", async () => {
          if (!confirm(t("queue.clear_confirm_one"))) return;
          try {
            const res = await api(`/api/posts/${p.id}/clear`, { method: "POST" });
            state.expandedPosts.delete(p.id);
            showToast(
              t("queue.clear_done", { t: res.deleted_targets || 0, p: res.deleted_posts || 0 })
            );
            await loadPosts();
            loadAnalytics().catch(() => {});
          } catch (err) {
            showToast(err.message, true);
          }
        });
        headerRow.append(toggle, clearPostBtn);
        box.append(headerRow);
      } else if (
        detail.targets.length > 0 &&
        detail.targets.every((tgt) => tgt.status === "published" || tgt.status === "skipped")
      ) {
        const headerRow = el("div", { class: "post-header-row" });
        const isArch = state.archivedIds.has(p.id);
        const archBtn = el(
          "button",
          { type: "button", class: "secondary" },
          isArch ? "Unarchive" : "Archive"
        );
        archBtn.addEventListener("click", async () => {
          await api(`/api/studio/posts/${p.id}/${isArch ? "unarchive" : "archive"}`, {
            method: "POST",
          });
          await loadPosts();
        });
        headerRow.append(toggle, archBtn);
        box.append(headerRow);
      } else {
        box.append(toggle);
      }

      if (isPostOpen) {
        const body = el("div", { class: "post-body" });
        const topMeta = el("div", { class: "row-between" });
        topMeta.append(el("div", { class: "meta-line" }, p.video_path));
        const hasRetryable = visibleTargets.some(
          (tgt) => tgt.status === "failed" || tgt.status === "skipped"
        );
        if (hasRetryable) {
          const allBtn = el("button", { type: "button", class: "primary" }, t("queue.requeue_all"));
          allBtn.addEventListener("click", async () => {
            try {
              await api(`/api/posts/${p.id}/requeue`, { method: "POST" });
              showToast("Re-queued all failed/skipped targets!");
              await loadPosts();
            } catch (err) {
              showToast(err.message, true);
            }
          });
          topMeta.append(allBtn);
        }
        body.append(topMeta);
        for (const tgt of visibleTargets) {
          const tb = el("div", { class: "target-block" });
          const head = el("div", { class: "target-head" });
          const label = tgt.account_name
            ? `${tgt.platform} · ${tgt.account_name}: ${t(`status.${tgt.status}`)}`
            : `${tgt.platform}: ${t(`status.${tgt.status}`)}`;
          if (tgt.platform === "facebook" && tgt.account_id) {
            head.append(buildAvatar(tgt.account_id, tgt.platform, tgt.account_name || tgt.platform, true));
          }
          head.append(
            el("span", { class: `pill ${tgt.status}` }, label),
            el(
              "span",
              { class: "meta-line" },
              t("queue.privacy_pair", { requested: p.privacy, effective: tgt.effective_privacy || "-" })
            )
          );
          appendOpenLink(head, tgt.platform_url);

          const events = eventsMap[tgt.id] || [];
          const isOpen = state.expandedTargets.has(tgt.id);
          const toggleBtn = el(
            "button",
            { type: "button", class: "secondary" },
            isOpen ? t("work.hide_details") : t("work.details", { n: events.length })
          );
          toggleBtn.addEventListener("click", () => {
            if (state.expandedTargets.has(tgt.id)) state.expandedTargets.delete(tgt.id);
            else state.expandedTargets.add(tgt.id);
            renderQueue();
          });
          head.append(toggleBtn);
          tb.append(head);
          tb.append(buildStepper(tgt.status, events));

          if (tgt.status === "uploading" && p.video_size > 0) {
            const pct = Math.min(100, Math.round((tgt.bytes_sent / p.video_size) * 100));
            tb.append(
              el(
                "div",
                { class: "meta-line" },
                `${pct}% (${formatBytes(tgt.bytes_sent)} / ${formatBytes(p.video_size)})`
              )
            );
            const bar = el("div", { class: "progress-wrap" });
            const fill = el("div", { class: "progress-fill" });
            fill.style.width = `${pct}%`;
            bar.append(fill);
            tb.append(bar);
          }

          tb.append(buildTargetActions(tgt));
          if (isOpen) {
            tb.append(buildTimeline(tgt, events));
          }
          body.append(tb);
        }
        box.append(body);
      }
      queueList.append(box);
    }

    scheduleAutoPoll(hasActive);
  }

  function scheduleAutoPoll(hasActive) {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    if (hasActive) {
      state.pollTimer = setTimeout(() => {
        loadPosts().catch(() => {});
      }, 3000);
    }
  }

  function renderFbBatchForm() {
    const container = document.getElementById("fb-batch-pages");
    if (!container) return;
    const prev = {};
    for (const card of container.querySelectorAll(".fb-page-card")) {
      const pid = card.dataset.pageId;
      prev[pid] = {
        enabled: card.querySelector(".fbp-enabled").checked,
        video_path: card.querySelector(".fbp-video").value,
        title: card.querySelector(".fbp-title").value,
        desc: card.querySelector(".fbp-desc").value,
        hashtags: card.querySelector(".fbp-tags").value,
        mode: card.querySelector(".fbp-mode").value,
        privacy: card.querySelector(".fbp-privacy").value,
        scheduled: card.querySelector(".fbp-scheduled").value,
        comment: card.querySelector(".fbp-comment").value,
        capFile: card.querySelector(".fbp-desc").dataset.captionFilename || "",
        capPath: card.querySelector(".fbp-desc").dataset.captionPath || "",
      };
    }

    clear(container);
    if (!state.fbPages.length) {
      container.append(el("p", { class: "muted" }, t("fb.batch_no_pages")));
      return;
    }

    for (const page of state.fbPages) {
      const saved = prev[page.external_id] || {};
      const card = el("div", { class: saved.enabled ? "fb-page-card active" : "fb-page-card" });
      card.dataset.pageId = page.external_id;

      const checkLabel = el("label", { class: "inline-check account-head" });
      const chk = el("input", { type: "checkbox", class: "fbp-enabled" });
      chk.checked = Boolean(saved.enabled);
      chk.addEventListener("change", () => {
        card.classList.toggle("active", chk.checked);
        updateFbSelectedBadge();
      });
      if (state.fbSearch && !page.display_name.toLowerCase().includes(state.fbSearch.toLowerCase())) {
        card.classList.add("hidden");
      }
      const titleBox = el("span", null);
      titleBox.append(
        el("strong", null, page.display_name),
        el("div", { class: "meta-line" }, `ID: ${page.external_id}`)
      );
      checkLabel.append(
        chk,
        buildAvatar(page.id, "facebook", page.display_name, false),
        titleBox
      );
      card.append(checkLabel);

      const grid = el("div", { class: "form-grid" });

      const vidLabel = el("label", { class: "full" });
      const vidHead = el("div", { class: "field-head" });
      const vidInput = el("input", {
        type: "text",
        class: "fbp-video",
        placeholder: "E:\\videos\\page-video.mp4",
      });
      vidInput.value = saved.video_path || "";
      const vidBrowse = el("button", { type: "button", class: "txt-btn" }, t("new.browse_short"));
      vidHead.append(el("span", null, t("fb.page_video_path")), vidBrowse);
      vidLabel.append(vidHead, vidInput);

      const fileLabel = el("label", { class: "full" }, t("fb.page_upload_file"));
      const fileInput = el("input", { type: "file", class: "fbp-file", accept: "video/*" });
      fileLabel.append(fileInput);

      const titleLabel = el("label", { class: "full" }, t("fb.page_title"));
      const titleInput = el("input", { type: "text", class: "fbp-title" });
      titleInput.value = saved.title || "";
      titleLabel.append(titleInput);

      const descLabel = el("label", { class: "full" });
      const descHead = el("div", { class: "field-head" });
      const descInput = el("textarea", { rows: "2", class: "fbp-desc" });
      descInput.value = saved.desc || "";
      if (saved.capFile) descInput.dataset.captionFilename = saved.capFile;
      if (saved.capPath) descInput.dataset.captionPath = saved.capPath;
      const txtBtn = el("button", { type: "button", class: "txt-btn" }, t("new.load_txt"));
      txtBtn.addEventListener("click", (ev) => {
        ev.preventDefault();
        pickTxtIntoTextarea(descInput);
      });
      descHead.append(el("span", null, t("fb.page_caption")), txtBtn);
      descLabel.append(descHead, descInput);

      const tagsLabel = el("label", null, t("fb.page_hashtags"));
      const tagsInput = el("input", {
        type: "text",
        class: "fbp-tags",
        placeholder: "ខ្មែរ, reels",
      });
      tagsInput.value = saved.hashtags || "";
      tagsLabel.append(tagsInput);

      const modeLabel = el("label", null, t("fb.page_mode"));
      const modeSel = el("select", { class: "fbp-mode" });
      modeSel.append(el("option", { value: "reel" }, "reel"), el("option", { value: "video" }, "video"));
      modeSel.value = saved.mode || "reel";
      modeLabel.append(modeSel);

      const privLabel = el("label", null, t("fb.page_privacy"));
      const privSel = el("select", { class: "fbp-privacy" });
      privSel.append(
        el("option", { value: "private" }, "draft / private"),
        el("option", { value: "public" }, "public")
      );
      privSel.value = saved.privacy || "private";
      privLabel.append(privSel);

      const schedLabel = el("label", null, t("fb.page_schedule"));
      const schedInput = el("input", { type: "datetime-local", class: "fbp-scheduled" });
      schedInput.value = saved.scheduled || "";
      schedLabel.append(schedInput);

      const commentLabel = el("label", { class: "full" }, t("fb.page_comment"));
      const commentInput = el("input", { type: "text", class: "fbp-comment" });
      commentInput.value = saved.comment || "";
      commentLabel.append(commentInput);

      vidBrowse.addEventListener("click", (ev) => {
        ev.preventDefault();
        pickVideoIntoInput(vidInput, {
          clearFileInput: fileInput,
          titleInput,
          descInput,
          tagsInput,
          commentInput,
        });
      });

      grid.append(
        vidLabel,
        fileLabel,
        titleLabel,
        descLabel,
        tagsLabel,
        modeLabel,
        privLabel,
        schedLabel,
        commentLabel
      );
      card.append(grid);
      container.append(card);
    }
    updateFbSelectedBadge();
  }

  function renderOverview() {
    const data = state.analytics;
    if (!data) return;
    const s = data.summary;
    const kpiWrap = document.getElementById("overview-kpis");
    clear(kpiWrap);
    const kpis = [
      ["overview.total_posts", s.total_posts, "", t("overview.volume", { mb: s.total_mb })],
      ["overview.published", s.published, "ok", ""],
      ["overview.scheduled", s.scheduled, "accent", ""],
      ["overview.working", s.working, "accent", ""],
      ["overview.action_needed", s.action_needed, "warn", ""],
      ["overview.failed", s.failed, "danger", ""],
      ["overview.accounts", s.connected_accounts, "", "YT / FB / TT"],
      ["overview.success_rate", `${s.success_rate}%`, "ok", ""],
    ];
    for (const [lblKey, val, tone, sub] of kpis) {
      const c = el("div", { class: tone ? `kpi-card ${tone}` : "kpi-card" });
      c.append(
        el("div", { class: "kpi-label" }, t(lblKey)),
        el("div", { class: "kpi-val" }, String(val))
      );
      if (sub) c.append(el("div", { class: "kpi-sub" }, sub));
      kpiWrap.append(c);
    }

    const platWrap = document.getElementById("overview-platforms");
    clear(platWrap);
    const totalAll = Math.max(1, s.total_targets || 1);
    for (const plat of ["youtube", "facebook", "tiktok"]) {
      const pb = data.platforms[plat] || { total: 0, published: 0, queued: 0, failed: 0 };
      const pct = Math.round((pb.total / totalAll) * 100);
      const row = el("div", { class: "plat-row" });
      const head = el("div", { class: "plat-row-head" });
      head.append(
        el("strong", null, plat.toUpperCase()),
        el("span", { class: "muted" }, `${pb.published} ok · ${pb.queued} queue · ${pb.failed} fail`)
      );
      const bg = el("div", { class: "meter-bg" });
      const fill = el("div", { class: `meter-fill ${plat}` });
      fill.style.width = `${pb.total > 0 ? Math.max(6, pct) : 0}%`;
      bg.append(fill);
      row.append(head, bg);
      platWrap.append(row);
    }

    const trendWrap = document.getElementById("overview-trend");
    clear(trendWrap);
    const trend = data.trend_7d || [];
    const maxVal = Math.max(1, ...trend.map((d) => d.published));
    for (const d of trend) {
      const col = el("div", { class: "bar-col" });
      const track = el("div", { class: "bar-track" });
      const fill = el("div", { class: "bar-fill" });
      fill.style.height = `${Math.round((d.published / maxVal) * 100)}%`;
      track.append(fill);
      col.append(
        el("span", { class: "bar-num" }, String(d.published)),
        track,
        el("span", { class: "bar-lbl" }, d.date.slice(5))
      );
      trendWrap.append(col);
    }

    const recWrap = document.getElementById("overview-recent");
    clear(recWrap);
    if (!(data.recent_events || []).length) {
      recWrap.append(el("p", { class: "muted" }, t("queue.empty")));
    } else {
      for (const ev of data.recent_events) {
        recWrap.append(
          el("div", { class: "log-line" }, `${ev.at} [${ev.platform.toUpperCase()}] ${ev.title} — ${ev.message}`)
        );
      }
    }
  }

  function renderAnalysis() {
    const data = state.analytics;
    if (!data) return;
    const synced = document.getElementById("analysis-synced-at");
    if (synced) {
      synced.textContent = data.synced_at
        ? t("analysis.synced_at", { ts: data.synced_at })
        : t("analysis.not_synced");
    }
    const wrap = document.getElementById("analysis-accounts");
    clear(wrap);
    const items = (data.accounts || []).filter(
      (a) => state.analysisFilter === "all" || a.platform === state.analysisFilter
    );
    if (!items.length) {
      wrap.append(el("p", { class: "muted" }, t("accounts.empty")));
      return;
    }
    for (const a of items) {
      const card = el("div", { class: "analysis-card" });
      const head = el("div", { class: "account-head" });
      const info = el("div", null);
      info.append(
        el("div", { class: "post-title" }, a.display_name),
        el("span", { class: `pill ${a.platform}` }, `${a.platform.toUpperCase()} · ${a.external_id}`)
      );
      head.append(buildAvatar(a.account_id, a.platform, a.display_name, false), info);
      card.append(head);

      const stats = el("div", { class: "mini-stats" });
      for (const [val, lbl] of [
        [a.published, t("overview.published")],
        [a.queued + a.working, t("overview.working")],
        [`${a.success_rate}%`, t("overview.success_rate")],
      ]) {
        const ms = el("div", { class: "mini-stat" });
        ms.append(el("div", { class: "num" }, String(val)), el("div", { class: "lbl" }, lbl));
        stats.append(ms);
      }
      card.append(stats);

      const live = a.live;
      if (live && a.platform === "youtube") {
        const strip = el("div", { class: "live-strip" });
        strip.append(
          el("span", null, `${t("analysis.subscribers")}: ${formatNum(live.subscribers)}`),
          el("span", null, `${t("analysis.views")}: ${formatNum(live.views)}`),
          el("span", null, `${t("analysis.videos")}: ${formatNum(live.videos)}`)
        );
        card.append(strip);
      } else if (live && a.platform === "facebook") {
        const strip = el("div", { class: "live-strip" });
        strip.append(
          el("span", null, `${t("analysis.followers")}: ${formatNum(live.followers)}`),
          el("span", null, `${t("analysis.likes")}: ${formatNum(live.likes)}`)
        );
        card.append(strip);
      } else if (a.platform === "tiktok") {
        card.append(el("div", { class: "meta-line" }, t("analysis.tt_note")));
      }

      const mb = (Number(a.bytes_uploaded || 0) / (1024 * 1024)).toFixed(1);
      card.append(
        el(
          "div",
          { class: "meta-line" },
          `${t("overview.volume", { mb })} | ${a.last_published_at || "-"}`
        )
      );
      wrap.append(card);
    }
  }

  async function loadAnalytics() {
    state.analytics = await api("/api/analytics");
    renderOverview();
    renderAnalysis();
  }

  function renderSchedule() {
    const box = document.getElementById("schedule-container");
    clear(box);
    const scheduled = state.posts.filter((d) => d.post.scheduled_at);
    if (!scheduled.length) {
      box.append(el("p", { class: "muted" }, t("schedule.empty")));
      return;
    }
    if (state.scheduleMode === "list") {
      for (const d of scheduled) {
        const row = el("div", { class: "post-row" });
        row.append(
          el("div", { class: "post-title" }, d.post.title),
          el("div", { class: "meta-line" }, d.post.scheduled_at)
        );
        box.append(row);
      }
      return;
    }
    const grid = el("div", { class: "cal-grid" });
    const now = new Date();
    const days = new Date(now.getFullYear(), now.getMonth() + 1, 0).getDate();
    for (let day = 1; day <= days; day += 1) {
      const cell = el("div", { class: "cal-day" });
      cell.append(el("strong", null, String(day)));
      const prefix = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
      cell.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        cell.classList.add("drag-over");
      });
      cell.addEventListener("dragleave", () => cell.classList.remove("drag-over"));
      cell.addEventListener("drop", async (ev) => {
        ev.preventDefault();
        cell.classList.remove("drag-over");
        const postId = ev.dataTransfer.getData("text/plain");
        const oldTime = ev.dataTransfer.getData("application/x-time") || "19:00";
        if (!postId) return;
        const newIso = `${prefix}T${oldTime}`;
        try {
          await api(`/api/studio/posts/${postId}/reschedule`, {
            method: "POST",
            body: JSON.stringify({ scheduled_at: newIso }),
          });
          showToast(`Rescheduled to ${newIso}!`);
          await loadPosts();
        } catch (err) {
          showToast(err.message, true);
        }
      });
      for (const d of scheduled) {
        if (d.post.scheduled_at.startsWith(prefix)) {
          const firstPlat = (d.targets[0] && d.targets[0].platform) || "";
          const hhmm = d.post.scheduled_at.slice(11, 16) || "19:00";
          const pill = el(
            "div",
            { class: `cal-pill ${firstPlat}`, draggable: "true", title: d.post.title },
            `${hhmm} ${d.post.title}`
          );
          pill.addEventListener("dragstart", (ev) => {
            ev.dataTransfer.setData("text/plain", d.post.id);
            ev.dataTransfer.setData("application/x-time", hhmm);
          });
          cell.append(pill);
        }
      }
      grid.append(cell);
    }
    box.append(grid);
  }

  async function loadPosts() {
    const data = await api("/api/posts");
    try {
      const arch = await api("/api/studio/archived");
      state.archivedIds = new Set(arch.post_ids || []);
    } catch { /* ignore */ }
    state.posts = data.posts || [];
    state.actionNeeded = data.action_needed || [];
    renderQueue();
    renderSchedule();
  }

  async function loadAccounts() {
    const data = await api("/api/accounts");
    const accounts = data.accounts || [];
    state.fbPages = accounts.filter(
      (a) => a.platform === "facebook" && a.external_id !== "default" && a.status === "connected"
    );
    renderFbBatchForm();
    renderNewPostFbPages();

    const ytSel = document.getElementById("f-yt-account");
    if (ytSel) {
      clear(ytSel);
      for (const a of accounts.filter(
        (x) => x.platform === "youtube" && x.external_id !== "default" && x.status === "connected"
      )) {
        const opt = el("option", { value: a.external_id }, a.is_default ? `${a.display_name} (${t("accounts.is_default")})` : a.display_name);
        if (a.is_default) opt.selected = true;
        ytSel.append(opt);
      }
    }
    const ttSel = document.getElementById("f-tt-account");
    if (ttSel) {
      clear(ttSel);
      for (const a of accounts.filter(
        (x) => x.platform === "tiktok" && x.external_id !== "default" && x.status === "connected"
      )) {
        const opt = el("option", { value: a.external_id }, a.is_default ? `${a.display_name} (${t("accounts.is_default")})` : a.display_name);
        if (a.is_default) opt.selected = true;
        ttSel.append(opt);
      }
    }

    const list = document.getElementById("accounts-list");
    clear(list);
    if (!accounts.length) {
      list.append(el("p", { class: "muted" }, t("accounts.empty")));
      return;
    }
    for (const acc of accounts) {
      const row = el("div", { class: "analysis-card" });
      const head = el("div", { class: "account-head" });
      const info = el("div", null);
      info.append(
        el("div", { class: "post-title" }, acc.display_name),
        el("div", { class: "meta-line" }, `${acc.platform.toUpperCase()} · ${acc.external_id} | ${acc.status}`)
      );
      head.append(buildAvatar(acc.id, acc.platform, acc.display_name, false), info);
      row.append(head);
      const actions = el("div", { class: "btn-row" });
      if (acc.is_default) {
        actions.append(el("span", { class: "pill published" }, t("accounts.is_default")));
      } else if (acc.status === "connected" && acc.external_id !== "default") {
        const defBtn = el("button", { type: "button", class: "secondary" }, t("accounts.set_default"));
        defBtn.addEventListener("click", async () => {
          try {
            await api(`/api/accounts/${acc.id}/set-default`, { method: "POST" });
            showToast("Default updated!");
            await loadAccounts();
          } catch (e) { showToast(e.message, true); }
        });
        actions.append(defBtn);
      }
      row.append(actions);
      list.append(row);
    }
  }

  async function loadLogs() {
    const data = await api("/api/logs?limit=200");
    const list = document.getElementById("logs-list");
    clear(list);
    if (!data.entries.length) {
      list.append(el("p", { class: "muted" }, t("logs.empty")));
      return;
    }
    for (const entry of data.entries) {
      list.append(
        el("div", { class: "log-line" }, `${entry.ts} [${entry.level}] ${entry.logger}: ${entry.msg}`)
      );
    }
  }

  async function loadLang(lang) {
    state.lang = lang;
    state.dict = await api(`/api/i18n/${lang}`);
    applyTranslations();
    renderQueue();
  }

  async function loadState() {
    state.appState = await api("/api/state");
    document.getElementById("s-lang").value = state.appState.ui_lang;
    document.getElementById("s-missed").value = state.appState.missed_policy;
    document.getElementById("s-move-posted").checked = state.appState.move_posted_to_folder !== false;
    document.getElementById("s-prod").checked = Boolean(state.appState.production_mode);
    await loadLang(state.appState.ui_lang);
  }

  function formPayload() {
    const kidsVal = document.getElementById("f-yt-kids").value;
    const schedRaw = document.getElementById("f-scheduled").value;
    let scheduledAt = null;
    if (schedRaw) {
      const d = new Date(schedRaw);
      if (!Number.isNaN(d.getTime())) scheduledAt = d.toISOString();
    }
    return {
      video_path: document.getElementById("f-video-path").value.trim(),
      thumbnail_path: document.getElementById("f-thumb-path").value.trim() || null,
      idempotency_key: state.formKey,
      title: document.getElementById("f-title").value,
      description: document.getElementById("f-desc").value,
      hashtags: document
        .getElementById("f-hashtags")
        .value.split(",")
        .map((s) => s.trim())
        .filter(Boolean),
      privacy: document.getElementById("f-privacy").value,
      ai_generated: document.getElementById("f-ai").checked,
      scheduled_at: scheduledAt,
      youtube_enabled: document.getElementById("t-yt").checked,
      youtube_account: (document.getElementById("f-yt-account") && document.getElementById("f-yt-account").value) || null,
      youtube_made_for_kids: kidsVal === "" ? null : kidsVal === "true",
      youtube_title: document.getElementById("f-yt-title").value || null,
      youtube_description: document.getElementById("f-yt-desc").value || null,
      facebook_enabled: document.getElementById("t-fb").checked,
      facebook_mode: document.getElementById("f-fb-mode").value,
      facebook_first_comment: document.getElementById("f-fb-comment").value || null,
      tiktok_enabled: document.getElementById("t-tt").checked,
      tiktok_account: (document.getElementById("f-tt-account") && document.getElementById("f-tt-account").value) || null,
      tiktok_mode: (document.getElementById("f-tt-mode") && document.getElementById("f-tt-mode").value) || "draft",
      tiktok_caption: document.getElementById("f-tt-caption").value || null,
      tiktok_direct_privacy_level: (document.getElementById("f-tt-privacy") && document.getElementById("f-tt-privacy").value) || null,
      tiktok_allow_comment: Boolean(document.getElementById("f-tt-comment") && document.getElementById("f-tt-comment").checked),
      tiktok_allow_duet: Boolean(document.getElementById("f-tt-duet") && document.getElementById("f-tt-duet").checked),
      tiktok_allow_stitch: Boolean(document.getElementById("f-tt-stitch") && document.getElementById("f-tt-stitch").checked),
      tiktok_brand_organic_toggle: Boolean(document.getElementById("f-tt-brand-org") && document.getElementById("f-tt-brand-org").checked),
      tiktok_brand_content_toggle: Boolean(document.getElementById("f-tt-brand-paid") && document.getElementById("f-tt-brand-paid").checked),
      tiktok_direct_consent_accepted: Boolean(document.getElementById("f-tt-consent") && document.getElementById("f-tt-consent").checked),
      caption_filename: document.getElementById("f-desc").dataset.captionFilename || null,
      caption_path: document.getElementById("f-desc").dataset.captionPath || null,
    };
  }

  function switchView(viewName) {
    for (const btn of document.querySelectorAll("#main-nav button")) {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    }
    for (const sec of document.querySelectorAll(".view")) {
      sec.classList.toggle("hidden", sec.id !== `view-${viewName}`);
    }
    if (viewName === "accounts" || viewName === "fb-batch") {
      loadAccounts().catch((e) => showToast(e.message, true));
    }
    if (viewName === "overview" || viewName === "analysis") {
      loadAnalytics().catch((e) => showToast(e.message, true));
    }
    if (viewName === "logs") loadLogs().catch((e) => showToast(e.message, true));
  }

  function connectSse() {
    if (typeof EventSource === "undefined") {
      setInterval(() => loadPosts().catch(() => {}), 5000);
      return;
    }
    const es = new EventSource("/api/events");
    es.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data || "{}");
        if (msg.event === "accounts_updated") {
          loadAccounts().catch(() => {});
          loadAnalytics().catch(() => {});
          return;
        }
      } catch { /* ignore */ }
      loadPosts().catch(() => {});
    };
    es.onerror = () => {
      es.close();
      setInterval(() => loadPosts().catch(() => {}), 5000);
    };
  }

  async function submitFbBatch(e) {
    e.preventDefault();
    if (state.batchSubmitting) return;
    state.batchSubmitting = true;
    const submitBtn = document.getElementById("btn-fb-batch-submit");
    submitBtn.disabled = true;
    try {
      const cards = Array.from(document.querySelectorAll("#fb-batch-pages .fb-page-card")).filter(
        (c) => c.querySelector(".fbp-enabled").checked
      );
      if (!cards.length) throw new Error("Select at least one Facebook Page.");

      const localBatchItems = [];
      let queuedCount = 0;
      const errMsgs = [];

      for (const card of cards) {
        const pageId = card.dataset.pageId;
        const fileInput = card.querySelector(".fbp-file");
        const videoPath = card.querySelector(".fbp-video").value.trim();
        const title = card.querySelector(".fbp-title").value.trim();
        const desc = card.querySelector(".fbp-desc").value;
        const hashtags = card
          .querySelector(".fbp-tags")
          .value.split(",")
          .map((s) => s.trim().replace(/^#+/, ""))
          .filter(Boolean);
        const mode = card.querySelector(".fbp-mode").value;
        const privacy = card.querySelector(".fbp-privacy").value;
        const schedRaw = card.querySelector(".fbp-scheduled").value;
        let scheduledAt = null;
        if (schedRaw) {
          const d = new Date(schedRaw);
          if (!Number.isNaN(d.getTime())) scheduledAt = d.toISOString();
        }
        const firstComment = card.querySelector(".fbp-comment").value.trim() || null;
        if (!title) throw new Error(`Enter a title for Page ${pageId}.`);

        if (fileInput.files && fileInput.files.length > 0) {
          const meta = {
            schema_version: 1,
            idempotency_key: newKey(),
            title,
            description: desc,
            hashtags,
            privacy,
            ai_generated: false,
            scheduled_at: scheduledAt,
            caption_filename: card.querySelector(".fbp-desc").dataset.captionFilename || null,
            caption_path: card.querySelector(".fbp-desc").dataset.captionPath || null,
            targets: {
              facebook: {
                account: pageId,
                mode,
                description: desc,
                first_comment: firstComment || undefined,
              },
            },
          };
          const fd = new FormData();
          fd.append("video", fileInput.files[0]);
          fd.append("metadata", JSON.stringify(meta));
          await api("/api/posts/upload", { method: "POST", body: fd });
          queuedCount += 1;
        } else {
          if (!videoPath) throw new Error(`Choose a video file or path for Page ${pageId}.`);
          localBatchItems.push({
            page_id: pageId,
            video_path: videoPath,
            idempotency_key: newKey(),
            title,
            description: desc,
            hashtags,
            mode,
            privacy,
            ai_generated: false,
            scheduled_at: scheduledAt,
            first_comment: firstComment,
            caption_filename: card.querySelector(".fbp-desc").dataset.captionFilename || null,
            caption_path: card.querySelector(".fbp-desc").dataset.captionPath || null,
          });
        }
      }

      if (localBatchItems.length > 0) {
        const res = await api("/api/posts/batch-facebook", {
          method: "POST",
          body: JSON.stringify({ items: localBatchItems }),
        });
        queuedCount += (res.created || []).length;
        for (const err of res.errors || []) errMsgs.push(`${err.page_id}: ${err.error}`);
      }

      if (errMsgs.length) {
        showToast(`${t("fb.batch_queued", { n: queuedCount })} | ${errMsgs.join("; ")}`, true);
      } else {
        showToast(t("fb.batch_queued", { n: queuedCount }));
      }
      await loadPosts();
      switchView("queue");
    } catch (err) {
      showToast(err.message, true);
    } finally {
      state.batchSubmitting = false;
      submitBtn.disabled = false;
    }
  }

  function bindEvents() {
    for (const btn of document.querySelectorAll("#main-nav button")) {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    }
    document.getElementById("btn-lang-en").addEventListener("click", () =>
      api("/api/settings", { method: "PATCH", body: JSON.stringify({ ui_lang: "en" }) })
        .then(() => loadLang("en"))
        .catch((e) => showToast(e.message, true))
    );
    document.getElementById("btn-lang-km").addEventListener("click", () =>
      api("/api/settings", { method: "PATCH", body: JSON.stringify({ ui_lang: "km" }) })
        .then(() => loadLang("km"))
        .catch((e) => showToast(e.message, true))
    );
    for (const id of ["f-title", "f-desc", "f-yt-title", "f-yt-desc", "f-tt-caption"]) {
      document.getElementById(id).addEventListener("input", updateCounters);
    }
    document.getElementById("btn-preview").addEventListener("click", async () => {
      try {
        const res = await api("/api/posts/preview", {
          method: "POST",
          body: JSON.stringify(formPayload()),
        });
        const pre = document.getElementById("preview-output");
        pre.textContent = JSON.stringify(res, null, 2);
        pre.classList.remove("hidden");
      } catch (err) {
        showToast(err.message, true);
      }
    });
    document.getElementById("new-post-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.submitting) return;
      state.submitting = true;
      const submitBtn = document.getElementById("btn-submit");
      submitBtn.disabled = true;
      try {
        const basePayload = formPayload();
        if (basePayload.tiktok_enabled && basePayload.tiktok_mode === "direct") {
          if (!basePayload.tiktok_direct_privacy_level) {
            throw new Error("TikTok Direct Post: choose a privacy level first.");
          }
          if (basePayload.tiktok_brand_content_toggle && basePayload.tiktok_direct_privacy_level === "SELF_ONLY") {
            throw new Error("TikTok forbids Branded content with SELF_ONLY visibility.");
          }
          if (!basePayload.tiktok_direct_consent_accepted) {
            throw new Error("TikTok Direct Post: accept the Music Usage & Publishing terms checkbox.");
          }
        }
        const rt = window.DAVIN_STUDIO_RUNTIME || {};
        if (
          basePayload.privacy === "public" &&
          state.appState &&
          !state.appState.safe_mode &&
          rt.confirm_public_post !== false &&
          !confirm("PRODUCTION MODE: This post will go PUBLIC immediately on live platforms. Continue?")
        ) {
          return;
        }
        const selectedCards = basePayload.facebook_enabled
          ? Array.from(document.querySelectorAll("#f-fb-pages-list .fb-page-card")).filter(
              (c) => c.querySelector(".nfp-enabled").checked
            )
          : [];
        const sharedPages = [];
        const customVideoPages = [];
        for (const c of selectedCards) {
          const customVideo = c.querySelector(".nfp-video").value.trim();
          const cTitle = c.querySelector(".nfp-title").value.trim();
          const cDesc = c.querySelector(".nfp-desc").value;
          const cTagsRaw = c.querySelector(".nfp-tags").value.trim();
          const cTags = cTagsRaw
            ? cTagsRaw.split(",").map((s) => s.trim().replace(/^#+/, "")).filter(Boolean)
            : null;
          const cCapFile = c.querySelector(".nfp-desc").dataset.captionFilename || null;
          const cCapPath = c.querySelector(".nfp-desc").dataset.captionPath || null;
          const item = {
            page_id: c.dataset.pageId,
            title: cTitle || null,
            description: cDesc || null,
            hashtags: cTags,
            caption_filename: cCapFile,
            caption_path: cCapPath,
          };
          if (customVideo) {
            customVideoPages.push({
              page_id: item.page_id,
              video_path: customVideo,
              idempotency_key: newKey(),
              title: item.title || basePayload.title,
              description: item.description !== null ? item.description : basePayload.description,
              hashtags: item.hashtags !== null ? item.hashtags : basePayload.hashtags,
              mode: basePayload.facebook_mode,
              privacy: basePayload.privacy,
              ai_generated: basePayload.ai_generated,
              scheduled_at: basePayload.scheduled_at,
              first_comment: basePayload.facebook_first_comment,
              caption_filename: item.caption_filename || basePayload.caption_filename,
              caption_path: item.caption_path || basePayload.caption_path,
            });
          } else {
            sharedPages.push(item);
          }
        }

        const fileInput = document.getElementById("f-upload-file");
        const hasMainTarget =
          basePayload.youtube_enabled ||
          basePayload.tiktok_enabled ||
          (basePayload.facebook_enabled && (sharedPages.length > 0 || selectedCards.length === 0));

        if (hasMainTarget) {
          if (fileInput.files && fileInput.files.length > 0) {
            const payload = basePayload;
            const targets = {};
            if (payload.youtube_enabled) {
              if (payload.youtube_made_for_kids === null) throw new Error("Choose Made for kids.");
              targets.youtube = {
                account: payload.youtube_account || undefined,
                made_for_kids: payload.youtube_made_for_kids,
                title: payload.youtube_title || undefined,
                description: payload.youtube_description || undefined,
              };
            }
            if (payload.facebook_enabled && (sharedPages.length > 0 || selectedCards.length === 0)) {
              targets.facebook = {
                account: sharedPages.length > 0 ? sharedPages[0].page_id : undefined,
                mode: payload.facebook_mode,
                first_comment: payload.facebook_first_comment || undefined,
              };
            }
            if (payload.tiktok_enabled) {
              targets.tiktok = {
                account: payload.tiktok_account || undefined,
                mode: payload.tiktok_mode || "draft",
                caption: payload.tiktok_caption || undefined,
              };
              if (payload.tiktok_mode === "direct") {
                targets.tiktok.direct_privacy_level = payload.tiktok_direct_privacy_level || undefined;
                targets.tiktok.allow_comment = payload.tiktok_allow_comment;
                targets.tiktok.allow_duet = payload.tiktok_allow_duet;
                targets.tiktok.allow_stitch = payload.tiktok_allow_stitch;
                targets.tiktok.brand_organic_toggle = payload.tiktok_brand_organic_toggle;
                targets.tiktok.brand_content_toggle = payload.tiktok_brand_content_toggle;
                targets.tiktok.direct_consent_accepted = payload.tiktok_direct_consent_accepted;
              }
            }
            const meta = {
              schema_version: 1,
              idempotency_key: payload.idempotency_key,
              title: payload.title,
              description: payload.description,
              hashtags: payload.hashtags,
              privacy: payload.privacy,
              ai_generated: payload.ai_generated,
              scheduled_at: payload.scheduled_at,
              caption_filename: payload.caption_filename,
              caption_path: payload.caption_path,
              facebook_pages: sharedPages,
              targets,
            };
            const fd = new FormData();
            fd.append("video", fileInput.files[0]);
            fd.append("metadata", JSON.stringify(meta));
            await api("/api/posts/upload", { method: "POST", body: fd });
          } else {
            const postBody = Object.assign({}, basePayload, {
              facebook_enabled:
                basePayload.facebook_enabled &&
                (sharedPages.length > 0 || selectedCards.length === 0),
              facebook_pages: sharedPages,
            });
            await api("/api/posts", { method: "POST", body: JSON.stringify(postBody) });
          }
        }

        if (customVideoPages.length > 0) {
          const batchRes = await api("/api/posts/batch-facebook", {
            method: "POST",
            body: JSON.stringify({ items: customVideoPages }),
          });
          if (batchRes.errors && batchRes.errors.length) {
            showToast(batchRes.errors.map((x) => `${x.page_id}: ${x.error}`).join("; "), true);
          }
        }

        state.formKey = newKey();
        showToast("Queued!");
        await loadPosts();
        switchView("queue");
      } catch (err) {
        showToast(err.message, true);
      } finally {
        state.submitting = false;
        submitBtn.disabled = false;
      }
    });
    document.getElementById("fb-batch-form").addEventListener("submit", submitFbBatch);
    document.getElementById("btn-sched-month").addEventListener("click", () => {
      state.scheduleMode = "month";
      renderSchedule();
    });
    document.getElementById("btn-sched-list").addEventListener("click", () => {
      state.scheduleMode = "list";
      renderSchedule();
    });
    document.getElementById("btn-refresh-logs").addEventListener("click", () =>
      loadLogs().catch((e) => showToast(e.message, true))
    );
    document.getElementById("btn-refresh-queue").addEventListener("click", () =>
      loadPosts().catch((e) => showToast(e.message, true))
    );
    const qSearch = document.getElementById("q-search");
    if (qSearch) {
      qSearch.addEventListener("input", () => {
        state.queueSearch = qSearch.value.trim();
        renderQueue();
      });
    }
    const qPlat = document.getElementById("q-platform");
    if (qPlat) {
      qPlat.addEventListener("change", () => {
        state.queuePlatform = qPlat.value;
        renderQueue();
      });
    }
    const qArch = document.getElementById("q-show-archived");
    if (qArch) {
      qArch.addEventListener("change", () => {
        state.showArchived = qArch.checked;
        renderQueue();
      });
    }
    document.getElementById("btn-clear-skipped").addEventListener("click", async () => {
      if (!confirm(t("queue.clear_confirm_bulk"))) return;
      try {
        const res = await api("/api/queue/clear-skipped", { method: "POST" });
        if (!res.deleted_targets && !res.deleted_posts) {
          showToast(t("queue.clear_nothing"));
        } else {
          showToast(
            t("queue.clear_done", { t: res.deleted_targets || 0, p: res.deleted_posts || 0 })
          );
        }
        await loadPosts();
        loadAnalytics().catch(() => {});
      } catch (err) {
        showToast(err.message, true);
      }
    });
    document.getElementById("btn-refresh-overview").addEventListener("click", () =>
      loadAnalytics().catch((e) => showToast(e.message, true))
    );
    for (const btn of document.querySelectorAll("[data-jump]")) {
      btn.addEventListener("click", () => switchView(btn.dataset.jump));
    }
    document.getElementById("fb-search").addEventListener("input", (e) => {
      state.fbSearch = e.target.value.trim();
      for (const card of document.querySelectorAll("#fb-batch-pages .fb-page-card")) {
        const txt = card.textContent.toLowerCase();
        card.classList.toggle(
          "hidden",
          Boolean(state.fbSearch && !txt.includes(state.fbSearch.toLowerCase()))
        );
      }
    });
    document.getElementById("btn-fb-select-all").addEventListener("click", () => {
      for (const card of document.querySelectorAll("#fb-batch-pages .fb-page-card")) {
        if (card.classList.contains("hidden")) continue;
        const chk = card.querySelector(".fbp-enabled");
        chk.checked = true;
        card.classList.add("active");
      }
      updateFbSelectedBadge();
    });
    document.getElementById("btn-fb-clear-all").addEventListener("click", () => {
      for (const card of document.querySelectorAll("#fb-batch-pages .fb-page-card")) {
        const chk = card.querySelector(".fbp-enabled");
        chk.checked = false;
        card.classList.remove("active");
      }
      updateFbSelectedBadge();
    });
    document.getElementById("btn-new-fb-all").addEventListener("click", () => {
      for (const card of document.querySelectorAll("#f-fb-pages-list .fb-page-card")) {
        const chk = card.querySelector(".nfp-enabled");
        chk.checked = true;
        card.classList.add("active");
      }
      updateNewFbBadge();
    });
    document.getElementById("btn-new-fb-none").addEventListener("click", () => {
      for (const card of document.querySelectorAll("#f-fb-pages-list .fb-page-card")) {
        const chk = card.querySelector(".nfp-enabled");
        chk.checked = false;
        card.classList.remove("active");
      }
      updateNewFbBadge();
    });
    for (const btn of document.querySelectorAll("#analysis-filter button")) {
      btn.addEventListener("click", () => {
        for (const b of document.querySelectorAll("#analysis-filter button")) {
          b.classList.toggle("active", b === btn);
        }
        state.analysisFilter = btn.dataset.plat;
        renderAnalysis();
      });
    }
    document.getElementById("btn-sync-live").addEventListener("click", async () => {
      const btn = document.getElementById("btn-sync-live");
      btn.disabled = true;
      btn.textContent = t("analysis.syncing");
      try {
        const res = await api("/api/analytics/sync-live", { method: "POST" });
        state.analytics = res;
        renderOverview();
        renderAnalysis();
        const sr = res.sync_result || {};
        showToast(`Synced ${sr.synced || 0} account(s).`);
      } catch (err) {
        showToast(err.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = t("analysis.sync_live");
      }
    });
    document.getElementById("fb-import-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const token = document.getElementById("f-fb-token").value.trim();
        await api("/api/accounts/facebook/import-token", {
          method: "POST",
          body: JSON.stringify({ user_token: token }),
        });
        document.getElementById("f-fb-token").value = "";
        showToast("Imported!");
        await loadAccounts();
      } catch (err) {
        showToast(err.message, true);
      }
    });
    document.getElementById("settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", {
          method: "PATCH",
          body: JSON.stringify({
            ui_lang: document.getElementById("s-lang").value,
            missed_policy: document.getElementById("s-missed").value,
            move_posted_to_folder: document.getElementById("s-move-posted").checked,
            production_mode: document.getElementById("s-prod").checked,
            confirm_text: document.getElementById("s-prod-confirm").value.trim() || null,
          }),
        });
        showToast("Saved!");
        await loadState();
      } catch (err) {
        showToast(err.message, true);
      }
    });
    document.getElementById("btn-backup").addEventListener("click", async () => {
      try {
        const res = await api("/api/backup", { method: "POST" });
        showToast(t("settings.backup_done", { path: res.backup_path }));
      } catch (err) {
        showToast(err.message, true);
      }
    });
    for (const [btnId, plat] of [
      ["btn-login-yt", "youtube"],
      ["btn-login-fb", "facebook"],
      ["btn-login-tt", "tiktok"],
    ]) {
      document.getElementById(btnId).addEventListener("click", async () => {
        try {
          const res = await api(`/api/accounts/oauth/${plat}/start`, {
            method: "POST",
            body: JSON.stringify({ with_business: true, with_comments: false, rerequest: true }),
          });
          document.getElementById("oauth-link-input").value = res.authorize_url;
          document.getElementById("oauth-link-open").setAttribute("href", res.authorize_url);
          document.getElementById("oauth-link-box").classList.remove("hidden");
          showToast(`Login link ready for ${plat}! Open tab or Copy Link for another Chrome profile.`);
        } catch (err) {
          showToast(err.message, true);
        }
      });
    }
    document.getElementById("btn-copy-oauth").addEventListener("click", async () => {
      const val = document.getElementById("oauth-link-input").value;
      try {
        await navigator.clipboard.writeText(val);
        showToast("Copied login link! Paste into another Chrome profile.");
      } catch {
        document.getElementById("oauth-link-input").select();
        showToast("Select & copy the link box.");
      }
    });
    document.getElementById("btn-hide-banner").addEventListener("click", () => {
      localStorage.setItem("hideModeBanner", "1");
      renderBanner();
    });
    document.getElementById("sidebar-mode-badge").addEventListener("click", () => {
      localStorage.removeItem("hideModeBanner");
      renderBanner();
    });
    for (const btn of document.querySelectorAll("[data-txt-target]")) {
      btn.addEventListener("click", (ev) => {
        ev.preventDefault();
        const target = document.getElementById(btn.dataset.txtTarget);
        if (target) pickTxtIntoTextarea(target);
      });
    }
    const browseVideoBtn = document.getElementById("btn-browse-video");
    if (browseVideoBtn) {
      browseVideoBtn.addEventListener("click", (ev) => {
        ev.preventDefault();
        pickVideoIntoInput(document.getElementById("f-video-path"), {
          clearFileInput: document.getElementById("f-upload-file"),
          titleInput: document.getElementById("f-title"),
          descInput: document.getElementById("f-desc"),
          tagsInput: document.getElementById("f-hashtags"),
          commentInput: document.getElementById("f-fb-comment"),
        });
      });
    }
  }

  async function init() {
    window.DAVIN_RELOAD_ACCOUNTS = loadAccounts;
    bindEvents();
    await loadState();
    await loadAccounts();
    await loadPosts();
    await loadAnalytics();
    connectSse();
  }

  init().catch((err) => showToast(err.message, true));
})();
