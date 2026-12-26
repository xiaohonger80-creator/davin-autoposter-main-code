/* Studio Pro UI — plain local JS, zero build step, textContent only (zero innerHTML). */
(() => {
  "use strict";

  const studioState = {
    accounts: [],
    groups: [],
    templates: [],
    slots: [],
    commentTpls: [],
    delayed: [],
    runtime: {},
    batchItems: [],
    activeTab: "batch",
    loaded: false,
  };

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
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function toast(msg, isErr = false) {
    const box = document.getElementById("toast");
    if (!box) return;
    box.textContent = msg;
    box.className = isErr ? "toast error" : "toast";
    setTimeout(() => box.classList.add("hidden"), 5500);
  }

  async function api(path, options = {}) {
    const headers = Object.assign({ "X-Autoposter": "1" }, options.headers || {});
    if (options.body && typeof options.body === "string" && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    return data;
  }

  function fbPages() {
    return studioState.accounts.filter(
      (a) => a.platform === "facebook" && a.status === "connected"
    );
  }

  function populateAccountSelect(sel, onlyFb = false) {
    if (!sel) return;
    const prev = sel.value;
    clear(sel);
    const items = onlyFb ? fbPages() : studioState.accounts;
    for (const a of items) {
      sel.append(el("option", { value: String(a.id) }, `${a.platform.toUpperCase()} · ${a.display_name}`));
    }
    if (prev) sel.value = prev;
  }

  function populateFbCheckboxes(wrap, className) {
    if (!wrap) return;
    const checked = new Set(
      Array.from(wrap.querySelectorAll("input:checked")).map((i) => i.value)
    );
    clear(wrap);
    for (const p of fbPages()) {
      const lbl = el("label", { class: "studio-chip-check" });
      const chk = el("input", { type: "checkbox", class: className, value: String(p.external_id) });
      chk.dataset.accountId = String(p.id);
      if (checked.has(String(p.external_id))) chk.checked = true;
      lbl.append(chk, document.createTextNode(p.display_name));
      wrap.append(lbl);
    }
    if (!fbPages().length) {
      wrap.append(el("span", { class: "muted" }, "No connected FB Pages yet."));
    }
  }

  function renderGroups() {
    const wrap = document.getElementById("sp-groups-list");
    const newPostGroups = document.getElementById("new-fb-groups");
    if (wrap) {
      clear(wrap);
      if (!studioState.groups.length) {
        wrap.append(el("p", { class: "muted" }, "No groups yet — create one to select 10+ Pages in 1 click!"));
      }
      for (const g of studioState.groups) {
        const row = el("div", { class: "studio-item" });
        const main = el("div", { class: "studio-item-main" });
        main.append(
          el("strong", null, g.name),
          el("span", { class: "meta-line" }, `${(g.account_ids || []).length} Page(s)`)
        );
        const del = el("button", { type: "button", class: "secondary danger-outline" }, "Delete");
        del.addEventListener("click", async () => {
          await api(`/api/studio/groups/${g.id}`, { method: "DELETE" });
          await loadAll();
        });
        row.append(main, del);
        wrap.append(row);
      }
    }
    if (newPostGroups) {
      clear(newPostGroups);
      for (const g of studioState.groups) {
        const btn = el("button", { type: "button", class: "secondary" }, `Group: ${g.name}`);
        btn.addEventListener("click", () => {
          const idSet = new Set((g.account_ids || []).map(String));
          const accMap = new Map(studioState.accounts.map((a) => [String(a.external_id), String(a.id)]));
          for (const card of document.querySelectorAll("#f-fb-pages-list .fb-page-card")) {
            const chk = card.querySelector(".nfp-enabled");
            const aid = accMap.get(card.dataset.pageId);
            if (aid && idSet.has(aid)) {
              chk.checked = true;
              card.classList.add("active");
            }
          }
          const fbEn = document.getElementById("t-fb");
          if (fbEn) fbEn.checked = true;
          toast(`Selected group '${g.name}'!`);
        });
        newPostGroups.append(btn);
      }
    }
  }

  function renderTemplates() {
    const wrap = document.getElementById("sp-templates-list");
    if (!wrap) return;
    clear(wrap);
    if (!studioState.templates.length) {
      wrap.append(el("p", { class: "muted" }, "No Page templates saved yet."));
      return;
    }
    for (const tpl of studioState.templates) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      const extras = [
        tpl.watermark_path ? "WM" : "",
        tpl.outro_path ? "Outro" : "",
      ].filter(Boolean).join(" · ");
      main.append(
        el("strong", null, `${tpl.display_name}${extras ? ` (${extras})` : ""}`),
        el("span", { class: "meta-line" }, `#${(tpl.hashtags || []).join(" #")} ${tpl.cta_text || ""}`.trim())
      );
      const del = el("button", { type: "button", class: "secondary danger-outline" }, "Delete");
      del.addEventListener("click", async () => {
        await api(`/api/studio/templates/${tpl.account_id}`, { method: "DELETE" });
        await loadAll();
      });
      row.append(main, del);
      wrap.append(row);
    }
  }

  function renderSlots() {
    const wrap = document.getElementById("sp-slots-list");
    if (!wrap) return;
    clear(wrap);
    if (!studioState.slots.length) {
      wrap.append(el("p", { class: "muted" }, "No daily slots yet (e.g. 11:30, 17:30, 20:00)."));
      return;
    }
    for (const s of studioState.slots) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      main.append(
        el("strong", null, `${s.time_hhmm} ${s.label ? `· ${s.label}` : ""}`),
        el("span", { class: "meta-line" }, `Days: ${s.days_csv}`)
      );
      const del = el("button", { type: "button", class: "secondary danger-outline" }, "Delete");
      del.addEventListener("click", async () => {
        await api(`/api/studio/slots/${s.id}`, { method: "DELETE" });
        await loadAll();
      });
      row.append(main, del);
      wrap.append(row);
    }
  }

  function renderCommentData() {
    const tplWrap = document.getElementById("sp-ctpl-list");
    if (tplWrap) {
      clear(tplWrap);
      for (const ct of studioState.commentTpls) {
        const row = el("div", { class: "studio-item" });
        const main = el("div", { class: "studio-item-main" });
        main.append(el("strong", null, ct.name), el("span", { class: "meta-line" }, ct.body));
        const useBtn = el("button", { type: "button", class: "secondary" }, "Use");
        useBtn.addEventListener("click", () => {
          const inp = document.getElementById("sp-dc-text");
          if (inp) inp.value = ct.body;
        });
        const del = el("button", { type: "button", class: "secondary danger-outline" }, "Delete");
        del.addEventListener("click", async () => {
          await api(`/api/studio/comment-templates/${ct.id}`, { method: "DELETE" });
          await loadAll();
        });
        row.append(main, useBtn, del);
        tplWrap.append(row);
      }
    }
    const dcWrap = document.getElementById("sp-dc-list");
    if (dcWrap) {
      clear(dcWrap);
      if (!studioState.delayed.length) {
        dcWrap.append(el("p", { class: "muted" }, "No delayed comments scheduled."));
        return;
      }
      for (const d of studioState.delayed) {
        const row = el("div", { class: "studio-item" });
        const main = el("div", { class: "studio-item-main" });
        main.append(
          el("strong", null, `${d.display_name} · ${d.status.toUpperCase()} (${d.run_at})`),
          el("span", { class: "meta-line" }, d.comment_text)
        );
        const del = el("button", { type: "button", class: "secondary danger-outline" }, "Delete");
        del.addEventListener("click", async () => {
          await api(`/api/studio/delayed-comments/${d.id}`, { method: "DELETE" });
          await loadAll();
        });
        row.append(main, del);
        dcWrap.append(row);
      }
    }
  }

  function renderBatchItems() {
    const wrap = document.getElementById("sp-batch-items");
    if (!wrap) return;
    clear(wrap);
    if (!studioState.batchItems.length) {
      wrap.append(el("p", { class: "muted" }, "Enter a folder path and click Scan Folder."));
      return;
    }
    for (const item of studioState.batchItems) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      main.append(
        el("strong", null, `${item.filename} (${item.size_mb} MiB)`),
        el(
          "span",
          { class: "meta-line" },
          `${item.caption_filename || "no .txt"} | ${item.thumbnail_path ? "thumb OK" : "no thumb"} | ${(item.hashtags || []).length} tags`
        )
      );
      row.append(main);
      wrap.append(row);
    }
  }

  function applyRuntimeToUi() {
    const rt = studioState.runtime;
    const setChk = (id, v) => {
      const n = document.getElementById(id);
      if (n) n.checked = Boolean(v);
    };
    const setVal = (id, v) => {
      const n = document.getElementById(id);
      if (n && v !== undefined && v !== null) n.value = String(v);
    };
    setChk("sp-rt-pause", rt.queue_paused);
    setVal("sp-rt-limit", rt.upload_limit_mbps ?? 0);
    setChk("sp-rt-night", rt.night_mode_enabled);
    setVal("sp-rt-nstart", rt.night_start_hhmm || "23:00");
    setVal("sp-rt-nend", rt.night_end_hhmm || "06:00");
    setVal("sp-rt-stagger", rt.stagger_minutes ?? 0);
    setVal("sp-rt-retention", rt.posted_retention_days ?? 30);
    setChk("sp-rt-confirm-pub", rt.confirm_public_post);
    setChk("sp-rt-daily-bk", rt.auto_daily_backup);
    setChk("sp-rt-auto-clean", rt.auto_cleanup_posted);
    setChk("sp-rt-hide-ph", rt.hide_placeholders);

    const pill = document.getElementById("btn-queue-pause-pill");
    if (pill) {
      pill.classList.toggle("paused", Boolean(rt.queue_paused));
      pill.textContent = rt.queue_paused ? "⏸ Queue Paused (Resume)" : "▶ Queue Active (Pause)";
    }
    window.DAVIN_STUDIO_RUNTIME = rt;
  }

  async function loadQuotasAndStorage() {
    const qWrap = document.getElementById("sp-quota-stats");
    const sWrap = document.getElementById("sp-storage-info");
    try {
      const q = await api("/api/studio/quotas-speed");
      if (qWrap) {
        clear(qWrap);
        for (const [k, v] of [
          ["YT Uploads (24h)", `${q.youtube_24h_uploads} / ${q.youtube_soft_limit}`],
          ["FB Reels (24h)", String(q.facebook_24h_reels)],
          ["Avg Speed", `${q.avg_upload_mbps || 0} MiB/s`],
          ["Est. 800 MiB", q.est_800mb_minutes ? `${q.est_800mb_minutes} min` : "-"],
        ]) {
          const card = el("div", { class: "studio-stat" });
          card.append(el("div", { class: "k" }, k), el("div", { class: "v" }, v));
          qWrap.append(card);
        }
      }
    } catch { /* ignore */ }
    try {
      const st = await api("/api/studio/storage");
      if (sWrap) {
        sWrap.textContent = `data/uploads/: ${st.total_uploads_mb} MiB | Posted/ older than ${st.retention_days}d: ${st.candidate_count} file(s) (${st.candidate_mb} MiB)`;
      }
    } catch { /* ignore */ }
  }

  async function loadHealth() {
    const wrap = document.getElementById("sp-health-list");
    if (!wrap) return;
    const res = await api("/api/studio/health");
    clear(wrap);
    for (const a of res.accounts || []) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      main.append(
        el("strong", null, `${a.platform.toUpperCase()} · ${a.display_name}`),
        el("span", { class: "meta-line" }, `${a.detail || "Not checked yet"} ${a.checked_at ? `(${a.checked_at})` : ""}`)
      );
      const st = a.health_status || "unknown";
      const cls = st === "ok" ? "badge-ok" : st === "warn" ? "badge-warn" : st === "error" || st === "reauth_required" ? "badge-err" : "pill";
      row.append(main, el("span", { class: cls }, st));
      wrap.append(row);
    }
  }

  async function loadBackups() {
    const wrap = document.getElementById("sp-backups-list");
    if (!wrap) return;
    const res = await api("/api/studio/backups");
    clear(wrap);
    if (!(res.backups || []).length) {
      wrap.append(el("p", { class: "muted" }, "No backups yet."));
      return;
    }
    for (const b of res.backups) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      main.append(el("strong", null, b.name), el("span", { class: "meta-line" }, `${b.size_kb} KiB · ${b.mtime}`));
      const btn = el("button", { type: "button", class: "secondary" }, "Restore");
      btn.addEventListener("click", async () => {
        if (!confirm(`Restore database from ${b.name}? (Current DB is backed up first.)`)) return;
        await api("/api/studio/backups/restore", {
          method: "POST",
          body: JSON.stringify({ backup_name: b.name }),
        });
        toast(`Restored ${b.name}!`);
      });
      row.append(main, btn);
      wrap.append(row);
    }
  }

  async function loadSnapshots() {
    const wrap = document.getElementById("sp-top-videos");
    if (!wrap) return;
    const res = await api("/api/studio/analytics/snapshots");
    clear(wrap);
    for (const p of (res.top_published || []).slice(0, 12)) {
      const row = el("div", { class: "studio-item" });
      const main = el("div", { class: "studio-item-main" });
      main.append(
        el("strong", null, p.title),
        el("span", { class: "meta-line" }, `${p.platform.toUpperCase()} · ${p.display_name} · ${p.published_at || "-"}`)
      );
      row.append(main);
      if (p.platform_url) {
        const a = el("a", { class: "open-link", href: p.platform_url, target: "_blank", rel: "noopener noreferrer" }, "Open");
        row.append(a);
      }
      wrap.append(row);
    }
    if (!wrap.children.length) wrap.append(el("p", { class: "muted" }, "No published videos yet."));
  }

  async function loadLiveFbStatus() {
    const box = document.getElementById("sp-live-fb-info");
    if (!box) return;
    const res = await api("/api/studio/fb-live-auth/status");
    box.textContent = `Connected FB Pages: ${res.fb_pages_count} | cloudflared installed: ${res.cloudflared_installed ? "YES ✓" : "NO"} | Helper: ${res.helper_script}`;
  }

  async function loadTelegramConfig() {
    const res = await api("/api/studio/telegram");
    const chatIn = document.getElementById("sp-tg-chat");
    const st = document.getElementById("sp-tg-status");
    if (chatIn && !chatIn.value && res.chat_id) chatIn.value = res.chat_id;
    if (st) {
      st.textContent = res.configured
        ? `Connected ✓ (source: ${res.source}, chat_id: ${res.chat_id})`
        : "Not connected yet — paste Bot Token & click Auto-Detect Chat ID.";
    }
  }

  async function loadAiConfig() {
    const res = await api("/api/studio/ai-config");
    const prov = document.getElementById("sp-ai-provider");
    const mdl = document.getElementById("sp-ai-model");
    const ep = document.getElementById("sp-ai-endpoint");
    const st = document.getElementById("sp-ai-key-status");
    if (prov) prov.value = res.provider || "offline";
    if (mdl) mdl.value = res.model || "";
    if (ep) ep.value = res.endpoint || "";
    if (st) st.textContent = res.has_api_key ? "API Key saved ✓ (hidden)" : "No key set (offline Khmer generator active)";
  }

  async function loadAll() {
    const [accs, grps, tpls, slots, ctpls, dcs, rt] = await Promise.all([
      api("/api/accounts"),
      api("/api/studio/groups"),
      api("/api/studio/templates"),
      api("/api/studio/slots"),
      api("/api/studio/comment-templates"),
      api("/api/studio/delayed-comments"),
      api("/api/studio/runtime"),
    ]);
    studioState.accounts = accs.accounts || [];
    studioState.groups = grps.groups || [];
    studioState.templates = tpls.templates || [];
    studioState.slots = slots.slots || [];
    studioState.commentTpls = ctpls.templates || [];
    studioState.delayed = dcs.comments || [];
    studioState.runtime = rt || {};
    studioState.loaded = true;

    populateFbCheckboxes(document.getElementById("sp-batch-fb-pages"), "sp-bfp");
    populateFbCheckboxes(document.getElementById("sp-group-pages"), "sp-grp-chk");
    populateAccountSelect(document.getElementById("sp-tpl-account"), true);
    populateAccountSelect(document.getElementById("sp-dc-account"), true);
    populateAccountSelect(document.getElementById("sp-opt-account"), true);
    renderGroups();
    renderTemplates();
    renderSlots();
    renderCommentData();
    applyRuntimeToUi();
    loadQuotasAndStorage().catch(() => {});
    loadHealth().catch(() => {});
    loadBackups().catch(() => {});
    loadSnapshots().catch(() => {});
    loadLiveFbStatus().catch(() => {});
    loadAiConfig().catch(() => {});
    loadTelegramConfig().catch(() => {});
  }

  function switchTab(tab) {
    studioState.activeTab = tab;
    for (const btn of document.querySelectorAll("#studio-tabs button")) {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    }
    for (const panel of document.querySelectorAll(".studio-panel")) {
      panel.classList.toggle("hidden", panel.dataset.panel !== tab);
    }
  }

  function applyTheme(name) {
    const allowed = new Set(["midnight", "emerald", "daylight"]);
    const theme = allowed.has(name) ? name : "midnight";
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem("davinTheme", theme); } catch { /* ignore */ }
    for (const btn of document.querySelectorAll("#theme-switch button")) {
      btn.classList.toggle("active", btn.dataset.themePick === theme);
    }
  }

  function bindEvents() {
    for (const btn of document.querySelectorAll("#theme-switch button")) {
      btn.addEventListener("click", () => applyTheme(btn.dataset.themePick));
    }
    for (const btn of document.querySelectorAll("#studio-tabs button")) {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    }
    const navBtn = document.querySelector('#main-nav button[data-view="studio"]');
    if (navBtn) {
      navBtn.addEventListener("click", () => {
        loadAll().catch((e) => toast(e.message, true));
      });
    }
    // Pause pill in Queue toolbar
    const pausePill = document.getElementById("btn-queue-pause-pill");
    if (pausePill) {
      pausePill.addEventListener("click", async () => {
        const next = !studioState.runtime.queue_paused;
        studioState.runtime = await api("/api/studio/runtime", {
          method: "PATCH",
          body: JSON.stringify({ queue_paused: next }),
        });
        applyRuntimeToUi();
        toast(next ? "Queue paused!" : "Queue resumed!");
      });
    }
    // Next Slot helper in New Post
    const nextSlotBtn = document.getElementById("btn-new-next-slot");
    if (nextSlotBtn) {
      nextSlotBtn.addEventListener("click", async () => {
        const res = await api("/api/studio/slots/next", { method: "POST" });
        if (!res.next_slot) {
          toast("No posting slots configured yet. Add slots in Studio Pro!", true);
          return;
        }
        document.getElementById("f-scheduled").value = res.next_slot;
        toast(`Scheduled for next open slot: ${res.next_slot}`);
      });
    }
    // AI Suggest helper in New Post
    const aiNewBtn = document.getElementById("btn-new-ai-suggest");
    if (aiNewBtn) {
      aiNewBtn.addEventListener("click", async () => {
        const topic = document.getElementById("f-title").value.trim() || "វីដេអូថ្មី";
        const res = await api("/api/studio/ai/suggest", {
          method: "POST",
          body: JSON.stringify({ topic, page_name: "Twenty4" }),
        });
        document.getElementById("f-title").value = res.title || topic;
        document.getElementById("f-desc").value = res.description || "";
        document.getElementById("f-hashtags").value = (res.hashtags || []).join(", ");
        document.getElementById("f-fb-comment").value = res.first_comment || "";
        toast(`Generated caption (${res.provider})!`);
      });
    }
    // Batch Folder Scan & Queue
    const scanBtn = document.getElementById("btn-sp-scan");
    if (scanBtn) {
      scanBtn.addEventListener("click", async () => {
        try {
          const folder = document.getElementById("sp-batch-folder").value.trim();
          const res = await api("/api/studio/batch-folder/scan", {
            method: "POST",
            body: JSON.stringify({ folder_path: folder }),
          });
          studioState.batchItems = res.items || [];
          renderBatchItems();
          toast(`Found ${res.count} video(s)!`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const browseFolderBtn = document.getElementById("btn-sp-browse-folder");
    if (browseFolderBtn) {
      browseFolderBtn.addEventListener("click", async () => {
        try {
          const inp = document.getElementById("sp-batch-folder");
          const res = await api("/api/studio/pick-file", {
            method: "POST",
            body: JSON.stringify({ kind: "folder", initial_dir: inp.value.trim() }),
          });
          if (!res.cancelled && res.path) {
            inp.value = res.path;
            toast(`Selected folder: ${res.path}`);
          }
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const qBatchBtn = document.getElementById("btn-sp-queue-batch");
    if (qBatchBtn) {
      qBatchBtn.addEventListener("click", async () => {
        if (!studioState.batchItems.length) {
          toast("Scan a folder first.", true);
          return;
        }
        const pageIds = Array.from(document.querySelectorAll("#sp-batch-fb-pages .sp-bfp:checked")).map((c) => c.value);
        try {
          const res = await api("/api/studio/batch-folder/queue", {
            method: "POST",
            body: JSON.stringify({
              items: studioState.batchItems,
              privacy: document.getElementById("sp-batch-privacy").value,
              youtube_enabled: document.getElementById("sp-batch-yt").checked,
              youtube_made_for_kids: false,
              facebook_page_ids: pageIds,
              tiktok_enabled: document.getElementById("sp-batch-tt").checked,
              use_spintax: document.getElementById("sp-batch-spintax").checked,
              auto_slots: document.getElementById("sp-batch-autoslot").checked,
            }),
          });
          toast(`Queued ${(res.created || []).length} video(s)! Errors: ${(res.errors || []).length}`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Posting Slots
    const addSlotBtn = document.getElementById("btn-sp-add-slot");
    if (addSlotBtn) {
      addSlotBtn.addEventListener("click", async () => {
        try {
          await api("/api/studio/slots", {
            method: "POST",
            body: JSON.stringify({
              label: document.getElementById("sp-slot-label").value.trim(),
              time_hhmm: document.getElementById("sp-slot-time").value.trim(),
              days_csv: document.getElementById("sp-slot-days").value.trim() || "0,1,2,3,4,5,6",
            }),
          });
          await loadAll();
          toast("Slot saved!");
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Spintax Preview
    const spinBtn = document.getElementById("btn-sp-spin-preview");
    if (spinBtn) {
      spinBtn.addEventListener("click", async () => {
        const res = await api("/api/studio/spintax/preview", {
          method: "POST",
          body: JSON.stringify({
            text: document.getElementById("sp-spin-input").value,
            hashtags: ["Khmer", "Reels", "Cambodia"],
            count: 3,
          }),
        });
        const out = document.getElementById("sp-spin-out");
        clear(out);
        for (const s of res.samples || []) {
          out.append(el("div", { class: "studio-item" }, `Page #${s.page_index}: ${s.text}  #${s.hashtags.join(" #")}`));
        }
      });
    }
    // Page Groups
    const grpBtn = document.getElementById("btn-sp-save-group");
    if (grpBtn) {
      grpBtn.addEventListener("click", async () => {
        try {
          const ids = Array.from(document.querySelectorAll("#sp-group-pages .sp-grp-chk:checked")).map((c) => Number(c.dataset.accountId));
          await api("/api/studio/groups", {
            method: "POST",
            body: JSON.stringify({
              name: document.getElementById("sp-group-name").value.trim(),
              account_ids: ids,
            }),
          });
          document.getElementById("sp-group-name").value = "";
          await loadAll();
          toast("Group saved!");
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Page Templates (+ Watermark & Outro)
    const tplBtn = document.getElementById("btn-sp-save-tpl");
    if (tplBtn) {
      tplBtn.addEventListener("click", async () => {
        try {
          await api("/api/studio/templates", {
            method: "PUT",
            body: JSON.stringify({
              account_id: Number(document.getElementById("sp-tpl-account").value),
              cta_text: document.getElementById("sp-tpl-cta").value.trim(),
              hashtags: document.getElementById("sp-tpl-tags").value.split(",").map((s) => s.trim()).filter(Boolean),
              first_comment_tpl: document.getElementById("sp-tpl-comment").value.trim(),
              watermark_path: document.getElementById("sp-tpl-wm").value.trim(),
              watermark_corner: document.getElementById("sp-tpl-wm-corner").value,
              outro_path: document.getElementById("sp-tpl-outro").value.trim(),
            }),
          });
          await loadAll();
          toast("Template saved!");
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Comment Templates & Delayed Comments
    const ctBtn = document.getElementById("btn-sp-save-ctpl");
    if (ctBtn) {
      ctBtn.addEventListener("click", async () => {
        await api("/api/studio/comment-templates", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("sp-ctpl-name").value.trim(),
            body: document.getElementById("sp-ctpl-body").value.trim(),
          }),
        });
        await loadAll();
        toast("Comment template saved!");
      });
    }
    const dcBtn = document.getElementById("btn-sp-sched-dc");
    if (dcBtn) {
      dcBtn.addEventListener("click", async () => {
        try {
          const mins = Number(document.getElementById("sp-dc-mins").value || 15);
          const runAt = new Date(Date.now() + mins * 60000).toISOString().slice(0, 19) + "Z";
          await api("/api/studio/delayed-comments", {
            method: "POST",
            body: JSON.stringify({
              account_id: Number(document.getElementById("sp-dc-account").value),
              platform_post_id: document.getElementById("sp-dc-postid").value.trim(),
              comment_text: document.getElementById("sp-dc-text").value.trim(),
              run_at: runAt,
            }),
          });
          await loadAll();
          toast(`Scheduled delayed comment in ${mins} min!`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Media Prep: Preflight / Stream / Frame Picker / Optimize
    const pfBtn = document.getElementById("btn-sp-preflight");
    if (pfBtn) {
      pfBtn.addEventListener("click", async () => {
        try {
          const vp = document.getElementById("sp-media-path").value.trim();
          const res = await api("/api/studio/media/preflight", {
            method: "POST",
            body: JSON.stringify({ video_path: vp }),
          });
          const out = document.getElementById("sp-media-badges");
          clear(out);
          for (const b of res.badges || []) out.append(el("span", { class: "badge-ok" }, b));
          for (const w of res.warnings || []) out.append(el("span", { class: "badge-warn" }, w));
          const v = document.getElementById("sp-video-preview");
          v.src = `/api/studio/media/stream?path=${encodeURIComponent(vp)}`;
          v.classList.remove("hidden");
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const frameBtn = document.getElementById("btn-sp-extract-frame");
    if (frameBtn) {
      frameBtn.addEventListener("click", async () => {
        try {
          const res = await api("/api/studio/media/extract-frame", {
            method: "POST",
            body: JSON.stringify({
              video_path: document.getElementById("sp-media-path").value.trim(),
              timestamp_sec: Number(document.getElementById("sp-frame-sec").value || 1),
            }),
          });
          const img = document.getElementById("sp-thumb-preview");
          img.src = res.preview_url;
          img.classList.remove("hidden");
          const tp = document.getElementById("f-thumb-path");
          if (tp) tp.value = res.thumbnail_path;
          toast(`Thumbnail saved: ${res.thumbnail_path}`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const optBtn = document.getElementById("btn-sp-optimize");
    if (optBtn) {
      optBtn.addEventListener("click", async () => {
        optBtn.disabled = true;
        try {
          const res = await api("/api/studio/media/optimize", {
            method: "POST",
            body: JSON.stringify({
              video_path: document.getElementById("sp-media-path").value.trim(),
              max_height: Number(document.getElementById("sp-opt-height").value || 1080),
              crf: Number(document.getElementById("sp-opt-crf").value || 23),
              account_id_for_branding: Number(document.getElementById("sp-opt-account").value) || null,
            }),
          });
          document.getElementById("sp-opt-out").textContent = `Done! ${res.original_mb} MiB → ${res.optimized_mb} MiB (saved ${res.saved_pct}%) — ${res.output_path}`;
          const vp = document.getElementById("f-video-path");
          if (vp) vp.value = res.output_path;
          toast(`Optimized! Saved ${res.saved_pct}%`);
        } catch (err) {
          toast(err.message, true);
        } finally {
          optBtn.disabled = false;
        }
      });
    }
    // AI Config & Suggest
    const aiSave = document.getElementById("btn-sp-ai-save");
    if (aiSave) {
      aiSave.addEventListener("click", async () => {
        const keyIn = document.getElementById("sp-ai-key").value.trim();
        await api("/api/studio/ai-config", {
          method: "PUT",
          body: JSON.stringify({
            provider: document.getElementById("sp-ai-provider").value,
            model: document.getElementById("sp-ai-model").value.trim(),
            endpoint: document.getElementById("sp-ai-endpoint").value.trim(),
            api_key: keyIn || null,
          }),
        });
        document.getElementById("sp-ai-key").value = "";
        await loadAiConfig();
        toast("AI config saved!");
      });
    }
    const aiTry = document.getElementById("btn-sp-ai-try");
    if (aiTry) {
      aiTry.addEventListener("click", async () => {
        const res = await api("/api/studio/ai/suggest", {
          method: "POST",
          body: JSON.stringify({
            topic: document.getElementById("sp-ai-topic").value.trim(),
            page_name: "Twenty4",
          }),
        });
        document.getElementById("sp-ai-out").textContent = `${res.title}\n\n${res.description}\n\n#${(res.hashtags || []).join(" #")}\n\nComment: ${res.first_comment}`;
      });
    }
    // Snapshots & CSV Export
    const snapBtn = document.getElementById("btn-sp-snapshot");
    if (snapBtn) {
      snapBtn.addEventListener("click", async () => {
        try {
          const res = await api("/api/studio/analytics/snapshot-now", { method: "POST" });
          await loadSnapshots();
          toast(`Saved ${res.saved} snapshot(s)!`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const csvBtn = document.getElementById("btn-export-csv");
    if (csvBtn) {
      csvBtn.addEventListener("click", () => {
        window.location.href = "/api/studio/export/csv";
      });
    }
    // Health, Cleanup Placeholders, Manual 10+ FB Page Add
    const ttModeSel = document.getElementById("f-tt-mode");
    const ttPanel = document.getElementById("tt-direct-panel");
    if (ttModeSel && ttPanel) {
      ttModeSel.addEventListener("change", () => {
        ttPanel.classList.toggle("hidden", ttModeSel.value !== "direct");
      });
    }
    const ttInfoBtn = document.getElementById("btn-tt-creator-info");
    if (ttInfoBtn) {
      ttInfoBtn.addEventListener("click", async () => {
        const st = document.getElementById("tt-creator-status");
        try {
          const res = await api("/api/studio/tiktok/creator-info");
          if (!res.has_publish_scope) {
            if (st) st.textContent = res.message || "Missing video.publish scope — re-login TikTok once.";
            toast(res.message || "Re-login TikTok to grant video.publish!", true);
            return;
          }
          const ci = res.creator_info || {};
          if (st) {
            st.textContent = `${ci.creator_nickname || res.display_name} · max ${ci.max_video_post_duration_sec || "?"}s`;
          }
          const privSel = document.getElementById("f-tt-privacy");
          if (privSel && Array.isArray(ci.privacy_level_options) && ci.privacy_level_options.length) {
            clear(privSel);
            privSel.append(el("option", { value: "" }, "-- Choose privacy --"));
            for (const opt of ci.privacy_level_options) {
              privSel.append(el("option", { value: String(opt) }, String(opt)));
            }
          }
          const setDis = (id, dis) => {
            const c = document.getElementById(id);
            if (c) {
              c.disabled = Boolean(dis);
              if (dis) c.checked = false;
            }
          };
          setDis("f-tt-comment", ci.comment_disabled);
          setDis("f-tt-duet", ci.duet_disabled);
          setDis("f-tt-stitch", ci.stitch_disabled);
          toast("Loaded TikTok creator info!");
        } catch (err) {
          if (st) st.textContent = err.message;
          toast(err.message, true);
        }
      });
    }
    for (const syncId of ["btn-sync-pages", "btn-sync-pages-fb"]) {
      const sb = document.getElementById(syncId);
      if (sb) {
        sb.addEventListener("click", async () => {
          const origText = sb.textContent;
          sb.disabled = true;
          sb.textContent = "Syncing…";
          try {
            const res = await api("/api/studio/accounts/sync-fb-pages", { method: "POST" });
            if (typeof window.DAVIN_RELOAD_ACCOUNTS === "function") {
              await window.DAVIN_RELOAD_ACCOUNTS();
            }
            await loadAll();
            const extra = (res.added_names || []).length ? `: ${res.added_names.join(", ")}` : "";
            toast(`Synced ${res.total_synced} Page(s) — ${res.newly_added} new${extra}!`);
          } catch (err) {
            toast(err.message, true);
          } finally {
            sb.disabled = false;
            sb.textContent = origText;
          }
        });
      }
    }
    const hcBtn = document.getElementById("btn-sp-health-check");
    if (hcBtn) {
      hcBtn.addEventListener("click", async () => {
        hcBtn.disabled = true;
        try {
          await api("/api/studio/health/check", { method: "POST" });
          await loadHealth();
          toast("Health check complete!");
        } finally {
          hcBtn.disabled = false;
        }
      });
    }
    const phBtn = document.getElementById("btn-sp-clean-ph");
    if (phBtn) {
      phBtn.addEventListener("click", async () => {
        const res = await api("/api/studio/accounts/cleanup-placeholders", { method: "POST" });
        toast(`Removed ${res.removed} placeholder(s), skipped ${res.skipped_referenced} referenced.`);
      });
    }
    const addPgBtn = document.getElementById("btn-sp-add-fb-page");
    if (addPgBtn) {
      addPgBtn.addEventListener("click", async () => {
        try {
          const res = await api("/api/studio/accounts/add-fb-page-manual", {
            method: "POST",
            body: JSON.stringify({
              page_id: document.getElementById("sp-mp-id").value.trim(),
              display_name: document.getElementById("sp-mp-name").value.trim(),
              page_access_token: document.getElementById("sp-mp-tok").value.trim(),
            }),
          });
          document.getElementById("sp-mp-tok").value = "";
          await loadAll();
          toast(`Added Page: ${res.account.display_name}!`);
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    // Runtime Controls, Notifications, Storage Cleanup
    const rtSave = document.getElementById("btn-sp-rt-save");
    if (rtSave) {
      rtSave.addEventListener("click", async () => {
        studioState.runtime = await api("/api/studio/runtime", {
          method: "PATCH",
          body: JSON.stringify({
            queue_paused: document.getElementById("sp-rt-pause").checked,
            upload_limit_mbps: Number(document.getElementById("sp-rt-limit").value || 0),
            night_mode_enabled: document.getElementById("sp-rt-night").checked,
            night_start_hhmm: document.getElementById("sp-rt-nstart").value,
            night_end_hhmm: document.getElementById("sp-rt-nend").value,
            stagger_minutes: Number(document.getElementById("sp-rt-stagger").value || 0),
            posted_retention_days: Number(document.getElementById("sp-rt-retention").value || 30),
            confirm_public_post: document.getElementById("sp-rt-confirm-pub").checked,
            auto_daily_backup: document.getElementById("sp-rt-daily-bk").checked,
            auto_cleanup_posted: document.getElementById("sp-rt-auto-clean").checked,
            hide_placeholders: document.getElementById("sp-rt-hide-ph").checked,
          }),
        });
        applyRuntimeToUi();
        toast("Studio runtime settings saved!");
      });
    }
    const tgDetect = document.getElementById("btn-sp-tg-detect");
    if (tgDetect) {
      tgDetect.addEventListener("click", async () => {
        try {
          const res = await api("/api/studio/telegram/detect-chat", {
            method: "POST",
            body: JSON.stringify({
              bot_token: document.getElementById("sp-tg-token").value.trim() || null,
            }),
          });
          const wrap = document.getElementById("sp-tg-chats");
          clear(wrap);
          const chats = res.chats || [];
          if (!chats.length) {
            wrap.append(el("p", { class: "muted" }, "No messages found yet — open your bot in Telegram, click Start or send 'hi', then click Auto-Detect again!"));
            return;
          }
          for (const ch of chats) {
            const row = el("div", { class: "studio-item" });
            row.append(
              el("span", null, `${ch.title} (${ch.chat_id})`),
              (() => {
                const b = el("button", { type: "button", class: "primary" }, "Use");
                b.addEventListener("click", () => {
                  document.getElementById("sp-tg-chat").value = ch.chat_id;
                  toast(`Selected Chat ID: ${ch.chat_id}`);
                });
                return b;
              })()
            );
            wrap.append(row);
          }
          if (chats.length === 1) {
            document.getElementById("sp-tg-chat").value = chats[0].chat_id;
          }
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const tgSave = document.getElementById("btn-sp-tg-save");
    if (tgSave) {
      tgSave.addEventListener("click", async () => {
        try {
          const tok = document.getElementById("sp-tg-token").value.trim();
          const cid = document.getElementById("sp-tg-chat").value.trim();
          await api("/api/studio/telegram", {
            method: "PUT",
            body: JSON.stringify({ bot_token: tok || null, chat_id: cid }),
          });
          document.getElementById("sp-tg-token").value = "";
          await loadTelegramConfig();
          toast("Telegram Bot saved!");
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const ntBtn = document.getElementById("btn-sp-notify-test");
    if (ntBtn) {
      ntBtn.addEventListener("click", async () => {
        try {
          const res = await api("/api/studio/notify/test", { method: "POST", body: JSON.stringify({}) });
          if (res.telegram_error) {
            toast(`Telegram failed: ${res.telegram_error}`, true);
          } else if (res.telegram_sent) {
            toast("Test alert sent to Telegram + Desktop!");
          } else {
            toast("Desktop toast sent! (Connect Telegram above to receive phone alerts.)");
          }
        } catch (err) {
          toast(err.message, true);
        }
      });
    }
    const clBtn = document.getElementById("btn-sp-cleanup-posted");
    if (clBtn) {
      clBtn.addEventListener("click", async () => {
        if (!confirm("Delete old copies inside data/uploads/Posted/ only? (Your original video folders are untouched.)")) return;
        const res = await api("/api/studio/storage/cleanup-posted", { method: "POST", body: JSON.stringify({}) });
        await loadQuotasAndStorage();
        toast(`Freed ${res.freed_mb} MiB (${res.removed} files)!`);
      });
    }
  }

  window.DAVIN_STUDIO_LOAD = loadAll;
  document.addEventListener("DOMContentLoaded", () => {
    let savedTheme = "midnight";
    try { savedTheme = localStorage.getItem("davinTheme") || "midnight"; } catch { /* ignore */ }
    applyTheme(savedTheme);
    bindEvents();
    loadAll().catch(() => {});
  });
})();
