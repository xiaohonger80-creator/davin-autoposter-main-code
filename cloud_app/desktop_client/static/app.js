/* DAVIN Autoposter Studio Desktop UI — zero secrets, textContent only. */
(() => {
  "use strict";

  const state = {
    mode: "login",
    accounts: [],
    fbPages: [],
    analytics: null,
    anFilter: "all",
  };

  function el(tag, attrs, text) {
    const n = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") n.className = v;
        else if (k === "disabled") n.disabled = Boolean(v);
        else n.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function toast(msg, err = false, boxId = "toast") {
    const box = document.getElementById(boxId) || document.getElementById("toast");
    box.textContent = msg;
    box.className = err ? "toast error" : "toast";
    setTimeout(() => box.classList.add("hidden"), 6000);
  }
  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body && typeof opts.body === "string" && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, Object.assign({}, opts, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    return data;
  }
  function makeDot(name) {
    const txt = String(name || "?").trim();
    const ch = txt ? Array.from(txt)[0].toUpperCase() : "?";
    const colors = ["#2563eb", "#0d9488", "#7c3aed", "#d97706", "#e11d48", "#0284c7"];
    let h = 0;
    for (let i = 0; i < txt.length; i += 1) h = (h * 31 + txt.charCodeAt(i)) >>> 0;
    const dot = el("span", { class: "avatar-dot" }, ch);
    dot.style.background = colors[h % colors.length];
    return dot;
  }
  function toUtcIso(localVal) {
    if (!localVal) return null;
    const d = new Date(localVal);
    return Number.isNaN(d.getTime()) ? null : d.toISOString();
  }
  function formatCountdown(isoUtc) {
    if (!isoUtc) return "ASAP";
    const diffSec = Math.round((new Date(isoUtc).getTime() - Date.now()) / 1000);
    if (diffSec <= 0) return "due now";
    const h = Math.floor(diffSec / 3600);
    const m = Math.floor((diffSec % 3600) / 60);
    const s = diffSec % 60;
    if (h > 0) return `in ${h}h ${m}m`;
    if (m > 0) return `in ${m}m ${s}s`;
    return `in ${s}s`;
  }
  function populateSelect(sel, items, valKey, labelKey) {
    clear(sel);
    for (const item of items) sel.append(el("option", { value: item[valKey] }, item[labelKey]));
  }
  function switchTab(tab) {
    for (const b of document.querySelectorAll("[data-tab]")) {
      b.classList.toggle("active", b.dataset.tab === tab);
    }
    for (const id of ["overview", "accounts", "schedule", "fb-batch", "youtube", "tiktok", "analysis", "work"]) {
      document.getElementById(`panel-${id}`).classList.toggle("hidden", id !== tab);
    }
    if (tab === "overview" || tab === "analysis") loadAnalytics().catch(() => {});
    if (tab === "schedule") loadScheduled().catch(() => {});
    if (tab === "work") loadJobs().catch(() => {});
  }

  function renderSessionData(data) {
    state.accounts = data.accounts || [];
    state.fbPages = data.facebook_pages || [];

    const accList = document.getElementById("accounts-list");
    clear(accList);
    if (!state.accounts.length) {
      accList.append(el("p", { class: "muted" }, "No accounts connected yet."));
    } else {
      for (const a of state.accounts) {
        const card = el("div", { class: "analysis-card" });
        const head = el("div", { class: "account-head" });
        const info = el("div");
        info.append(
          el("strong", null, a.display_name),
          el("div", { class: "muted" }, `${a.platform.toUpperCase()} · ${a.external_id}`)
        );
        head.append(makeDot(a.display_name), info);
        card.append(head);
        accList.append(card);
      }
    }

    const ytAccs = state.accounts.filter((x) => x.platform === "youtube");
    const ttAccs = state.accounts.filter((x) => x.platform === "tiktok");
    populateSelect(document.getElementById("yt-channel"), ytAccs, "external_id", "display_name");
    populateSelect(document.getElementById("sc-yt-channel"), ytAccs, "external_id", "display_name");
    populateSelect(document.getElementById("tt-account"), ttAccs, "external_id", "display_name");
    populateSelect(document.getElementById("sc-tt-account"), ttAccs, "external_id", "display_name");

    const pagesWrap = document.getElementById("fb-pages-container");
    clear(pagesWrap);
    const schedPagesWrap = document.getElementById("sc-fb-pages");
    clear(schedPagesWrap);
    if (!state.fbPages.length) {
      pagesWrap.append(el("p", { class: "muted" }, "Connect Facebook or click Refresh FB Pages."));
      schedPagesWrap.append(el("p", { class: "muted" }, "No Facebook Pages loaded yet."));
      return;
    }

    for (const pg of state.fbPages) {
      const card = el("div", { class: "page-card" });
      card.dataset.pageId = pg.page_id;
      card.dataset.pageName = pg.name;
      const chkLabel = el("label", { class: "inline account-head" });
      const chk = el("input", { type: "checkbox", class: "pg-on" });
      chk.addEventListener("change", () => card.classList.toggle("active", chk.checked));
      chkLabel.append(chk, makeDot(pg.name), el("strong", null, `${pg.name} (${pg.page_id})`));
      const fields = el("div", { class: "page-fields" });
      fields.append(
        el("input", { type: "text", class: "pg-path", placeholder: "Video path" }),
        el("input", { type: "text", class: "pg-title", placeholder: "Title" }),
        el("textarea", { rows: "2", class: "pg-desc", placeholder: "Caption" }),
        el("input", { type: "text", class: "pg-tags", placeholder: "Hashtags (comma separated)" })
      );
      const stateSel = el("select", { class: "pg-state" });
      stateSel.append(el("option", { value: "DRAFT" }, "DRAFT"), el("option", { value: "PUBLISHED" }, "PUBLISHED"));
      fields.append(stateSel);
      card.append(chkLabel, fields);
      pagesWrap.append(card);

      const scCard = el("div", { class: "page-card" });
      scCard.dataset.pageId = pg.page_id;
      scCard.dataset.pageName = pg.name;
      const scChkLabel = el("label", { class: "inline account-head" });
      const scChk = el("input", { type: "checkbox", class: "sc-pg-on" });
      scChk.addEventListener("change", () => scCard.classList.toggle("active", scChk.checked));
      scChkLabel.append(scChk, makeDot(pg.name), el("strong", null, `${pg.name} (${pg.page_id})`));
      const scFields = el("div", { class: "page-fields" });
      const scState = el("select", { class: "sc-pg-state" });
      scState.append(el("option", { value: "DRAFT" }, "DRAFT"), el("option", { value: "PUBLISHED" }, "PUBLISHED"));
      scFields.append(
        scState,
        el("input", { type: "text", class: "sc-pg-video", placeholder: "Optional custom video path (blank = shared)" }),
        el("input", { type: "text", class: "sc-pg-title", placeholder: "Optional custom title" }),
        el("input", { type: "text", class: "sc-pg-desc", placeholder: "Optional custom caption" })
      );
      scCard.append(scChkLabel, scFields);
      schedPagesWrap.append(scCard);
    }
  }

  function renderOverview() {
    const d = state.analytics;
    if (!d) return;
    const s = d.summary;
    const kpiWrap = document.getElementById("ov-kpis");
    clear(kpiWrap);
    for (const [lbl, val, tone] of [
      ["Total Jobs", s.total, ""],
      ["Published", s.published, "ok"],
      ["Scheduled", s.scheduled, "accent"],
      ["Failed", s.failed, "danger"],
      ["Connected", s.connected_accounts, ""],
      ["Success Rate", `${s.success_rate}%`, "ok"],
    ]) {
      const c = el("div", { class: tone ? `kpi-card ${tone}` : "kpi-card" });
      c.append(el("div", { class: "kpi-label" }, lbl), el("div", { class: "kpi-val" }, String(val)));
      kpiWrap.append(c);
    }
    const platWrap = document.getElementById("ov-platforms");
    clear(platWrap);
    const denom = Math.max(1, s.total || 1);
    for (const plat of ["youtube", "facebook", "tiktok"]) {
      const pb = d.platforms[plat] || { total: 0, published: 0, scheduled: 0, failed: 0 };
      const row = el("div", { class: "plat-row" });
      const head = el("div", { class: "plat-row-head" });
      head.append(
        el("strong", null, plat.toUpperCase()),
        el("span", { class: "muted" }, `${pb.published} ok · ${pb.scheduled} sched · ${pb.failed} fail`)
      );
      const bg = el("div", { class: "meter-bg" });
      const fill = el("div", { class: `meter-fill ${plat}` });
      fill.style.width = `${pb.total > 0 ? Math.max(6, Math.round((pb.total / denom) * 100)) : 0}%`;
      bg.append(fill);
      row.append(head, bg);
      platWrap.append(row);
    }
    const tWrap = document.getElementById("ov-trend");
    clear(tWrap);
    const trend = d.trend_7d || [];
    const maxV = Math.max(1, ...trend.map((x) => x.published));
    for (const x of trend) {
      const col = el("div", { class: "bar-col" });
      const tr = el("div", { class: "bar-track" });
      const fl = el("div", { class: "bar-fill" });
      fl.style.height = `${Math.round((x.published / maxV) * 100)}%`;
      tr.append(fl);
      col.append(el("span", { class: "bar-num" }, String(x.published)), tr, el("span", { class: "bar-lbl" }, x.date.slice(5)));
      tWrap.append(col);
    }
  }

  function renderAnalysis() {
    const d = state.analytics;
    if (!d) return;
    const wrap = document.getElementById("an-accounts");
    clear(wrap);
    const items = (d.accounts || []).filter((a) => state.anFilter === "all" || a.platform === state.anFilter);
    if (!items.length) {
      wrap.append(el("p", { class: "muted" }, "No accounts yet."));
      return;
    }
    for (const a of items) {
      const card = el("div", { class: "analysis-card" });
      const head = el("div", { class: "account-head" });
      const info = el("div");
      info.append(
        el("strong", null, a.display_name),
        el("div", null, el("span", { class: `pill ${a.platform}` }, `${a.platform.toUpperCase()} · ${a.account_id}`))
      );
      head.append(makeDot(a.display_name), info);
      const stats = el("div", { class: "mini-stats" });
      for (const [v, l] of [[a.published, "Published"], [a.scheduled, "Scheduled"], [`${a.success_rate}%`, "Rate"]]) {
        const ms = el("div", { class: "mini-stat" });
        ms.append(el("div", { class: "num" }, String(v)), el("div", { class: "lbl" }, l));
        stats.append(ms);
      }
      card.append(head, stats, el("div", { class: "muted" }, `Last: ${a.last_published_at || "-"}`));
      wrap.append(card);
    }
  }

  async function loadAnalytics() {
    state.analytics = await api("/api/analytics");
    renderOverview();
    renderAnalysis();
  }

  async function refreshSession() {
    const data = await api("/api/session");
    const srvWrap = document.getElementById("wrap-server");
    if (srvWrap) srvWrap.classList.toggle("hidden", Boolean(data.server_locked));
    if (data.server_url) document.getElementById("f-server").value = data.server_url;
    if (!data.authenticated) {
      document.getElementById("view-login").classList.remove("hidden");
      document.getElementById("view-app").classList.add("hidden");
      return;
    }
    document.getElementById("view-login").classList.add("hidden");
    document.getElementById("view-app").classList.remove("hidden");
    renderSessionData(data);
    await loadAnalytics();
  }

  async function loadScheduled() {
    const data = await api("/api/jobs?status=scheduled");
    const box = document.getElementById("scheduled-list");
    clear(box);
    if (!data.jobs.length) { box.append(el("p", { class: "muted" }, "No scheduled posts waiting.")); return; }
    for (const j of data.jobs) {
      const card = el("div", { class: "job-card" });
      card.append(
        el("span", { class: `pill ${j.status}` }, `${j.platform.toUpperCase()} · ${j.account_name}`),
        el("div", null, j.title),
        el("div", { class: "muted" }, `Runs at: ${j.scheduled_at ? new Date(j.scheduled_at).toLocaleString() : "ASAP"} (${formatCountdown(j.scheduled_at)})`)
      );
      const row = el("div", { class: "btn-row" });
      const postNow = el("button", { type: "button", class: "primary" }, "Post Now");
      postNow.addEventListener("click", async () => {
        try {
          await api(`/api/jobs/${j.id}/reschedule`, { method: "PATCH", body: JSON.stringify({ scheduled_at: null }) });
          await loadScheduled(); await loadJobs(); await loadAnalytics();
        } catch (err) { toast(err.message, true); }
      });
      const cancelBtn = el("button", { type: "button", class: "danger" }, "Cancel");
      cancelBtn.addEventListener("click", async () => {
        try {
          await api(`/api/jobs/${j.id}/cancel`, { method: "POST" });
          await loadScheduled(); await loadJobs(); await loadAnalytics();
        } catch (err) { toast(err.message, true); }
      });
      row.append(postNow, cancelBtn);
      card.append(row);
      box.append(card);
    }
  }

  async function loadJobs() {
    const data = await api("/api/jobs");
    const box = document.getElementById("jobs-list");
    clear(box);
    if (!data.jobs.length) { box.append(el("p", { class: "muted" }, "No jobs yet.")); return; }
    for (const j of data.jobs) {
      const card = el("div", { class: "job-card" });
      card.append(
        el("span", { class: `pill ${j.status}` }, `${j.platform} · ${j.account_name}: ${j.status}`),
        el("div", null, j.title)
      );
      if (j.platform_url && (j.platform_url.startsWith("https://") || j.platform_url.startsWith("http://"))) {
        card.append(el("a", { class: "link", href: j.platform_url, target: "_blank", rel: "noopener noreferrer" }, "Open link"));
      }
      if (j.last_error) card.append(el("div", { class: "muted" }, `Error: ${j.last_error}`));
      for (const ev of j.events || []) {
        card.append(el("div", { class: "muted" }, `${ev.at} [${ev.from_status || "-"} → ${ev.to_status || "-"}] ${ev.message}`));
      }
      box.append(card);
    }
  }

  function applyCreatorInfo(ci, prefix) {
    const box = document.getElementById(`${prefix}-creator-box`);
    box.textContent = `Creator: ${ci.creator_nickname || "-"} | Max duration: ${ci.max_video_post_duration_sec || "?"}s`;
    box.classList.remove("hidden");
    const priv = document.getElementById(`${prefix}-privacy`);
    clear(priv);
    priv.append(el("option", { value: "" }, "-- Choose privacy --"));
    for (const opt of ci.privacy_level_options || []) priv.append(el("option", { value: opt }, opt));
    for (const [k, dis] of [["comment", ci.comment_disabled], ["duet", ci.duet_disabled], ["stitch", ci.stitch_disabled]]) {
      const chk = document.getElementById(`${prefix}-${k}`);
      chk.checked = false; chk.disabled = Boolean(dis);
    }
  }

  function bind() {
    document.getElementById("btn-km").addEventListener("click", () => { document.documentElement.lang = "km"; });
    document.getElementById("btn-en").addEventListener("click", () => { document.documentElement.lang = "en"; });
    document.getElementById("tab-login").addEventListener("click", () => {
      state.mode = "login";
      document.getElementById("tab-login").classList.add("active");
      document.getElementById("tab-register").classList.remove("active");
      document.getElementById("wrap-name").classList.add("hidden");
    });
    document.getElementById("tab-register").addEventListener("click", () => {
      state.mode = "register";
      document.getElementById("tab-register").classList.add("active");
      document.getElementById("tab-login").classList.remove("active");
      document.getElementById("wrap-name").classList.remove("hidden");
    });
    document.getElementById("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/session/login", {
          method: "POST",
          body: JSON.stringify({
            server_url: document.getElementById("f-server").value.trim(),
            email: document.getElementById("f-email").value.trim(),
            password: document.getElementById("f-password").value,
            display_name: document.getElementById("f-name").value.trim(),
            mode: state.mode,
          }),
        });
        await refreshSession();
      } catch (err) { toast(err.message, true, "toast-login"); }
    });
    document.getElementById("btn-logout").addEventListener("click", async () => {
      await api("/api/session/logout", { method: "POST" });
      await refreshSession();
    });
    for (const btn of document.querySelectorAll("[data-tab]")) btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    for (const btn of document.querySelectorAll("[data-jump]")) btn.addEventListener("click", () => switchTab(btn.dataset.jump));
    for (const btn of document.querySelectorAll("#an-filter button")) {
      btn.addEventListener("click", () => {
        for (const b of document.querySelectorAll("#an-filter button")) b.classList.toggle("active", b === btn);
        state.anFilter = btn.dataset.plat;
        renderAnalysis();
      });
    }
    for (const [id, plat] of [["btn-c-yt", "youtube"], ["btn-c-fb", "facebook"], ["btn-c-tt", "tiktok"]]) {
      document.getElementById(id).addEventListener("click", async () => {
        try {
          await api(`/api/oauth/${plat}/start`, { method: "POST" });
          toast(`Opened browser for ${plat}. Click Sync Status after approving.`);
        } catch (err) { toast(err.message, true); }
      });
    }
    document.getElementById("btn-sync").addEventListener("click", () => refreshSession().catch((e) => toast(e.message, true)));
    document.getElementById("btn-refresh-overview").addEventListener("click", () => loadAnalytics().catch(() => {}));
    document.getElementById("btn-refresh-analysis").addEventListener("click", () => loadAnalytics().catch(() => {}));
    document.getElementById("btn-refresh-sched").addEventListener("click", () => loadScheduled().catch(() => {}));
    document.getElementById("btn-refresh-jobs").addEventListener("click", () => loadJobs().catch(() => {}));
    document.getElementById("btn-refresh-pages").addEventListener("click", async () => {
      try { await api("/api/fb-pages/refresh", { method: "POST" }); await refreshSession(); toast("FB Pages refreshed!"); }
      catch (err) { toast(err.message, true); }
    });
    document.getElementById("btn-run-due").addEventListener("click", async () => {
      try {
        const res = await api("/api/schedule/run-due", { method: "POST" });
        toast(`Executed ${res.ran} due job(s).`);
        await loadScheduled(); await loadJobs(); await loadAnalytics();
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("sc-tt-commercial").addEventListener("change", (e) => {
      document.getElementById("sc-tt-commercial-opts").classList.toggle("hidden", !e.target.checked);
    });
    document.getElementById("tt-commercial").addEventListener("change", (e) => {
      document.getElementById("tt-commercial-opts").classList.toggle("hidden", !e.target.checked);
    });
    document.getElementById("btn-sc-tt-creator").addEventListener("click", async () => {
      const openId = document.getElementById("sc-tt-account").value;
      if (!openId) { toast("Connect a TikTok account first.", true); return; }
      try {
        const res = await api(`/api/tiktok/${encodeURIComponent(openId)}/creator-info`);
        applyCreatorInfo(res.creator_info || {}, "sc-tt");
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("btn-tt-creator").addEventListener("click", async () => {
      const openId = document.getElementById("tt-account").value;
      if (!openId) { toast("Connect a TikTok account first.", true); return; }
      try {
        const res = await api(`/api/tiktok/${encodeURIComponent(openId)}/creator-info`);
        applyCreatorInfo(res.creator_info || {}, "tt");
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("schedule-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const schedIso = toUtcIso(document.getElementById("sc-time").value);
      const payload = {
        video_path: document.getElementById("sc-path").value.trim(),
        title: document.getElementById("sc-title").value.trim(),
        description: document.getElementById("sc-desc").value,
        hashtags: document.getElementById("sc-tags").value.split(",").map((s) => s.trim()).filter(Boolean),
        scheduled_at: schedIso,
        post_now: !schedIso,
        youtube: null,
        facebook_pages: [],
        tiktok: null,
      };
      if (document.getElementById("sc-yt-on").checked) {
        const sel = document.getElementById("sc-yt-channel");
        payload.youtube = {
          channel_id: sel.value,
          channel_name: sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : "",
          privacy_status: document.getElementById("sc-yt-privacy").value,
          made_for_kids: document.getElementById("sc-yt-kids").checked,
          ai_generated: document.getElementById("sc-yt-ai").checked,
        };
      }
      for (const c of document.querySelectorAll("#sc-fb-pages .page-card")) {
        if (!c.querySelector(".sc-pg-on").checked) continue;
        payload.facebook_pages.push({
          page_id: c.dataset.pageId,
          page_name: c.dataset.pageName,
          publish_state: c.querySelector(".sc-pg-state").value,
          video_path: c.querySelector(".sc-pg-video").value.trim() || null,
          title: c.querySelector(".sc-pg-title").value.trim() || null,
          description: c.querySelector(".sc-pg-desc").value || null,
        });
      }
      if (document.getElementById("sc-tt-on").checked) {
        const sel = document.getElementById("sc-tt-account");
        const dur = document.getElementById("sc-tt-duration").value;
        payload.tiktok = {
          open_id: sel.value,
          account_name: sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : "",
          options: {
            title: payload.title,
            privacy_level: document.getElementById("sc-tt-privacy").value,
            allow_comment: document.getElementById("sc-tt-comment").checked,
            allow_duet: document.getElementById("sc-tt-duet").checked,
            allow_stitch: document.getElementById("sc-tt-stitch").checked,
            commercial_content_toggle: document.getElementById("sc-tt-commercial").checked,
            brand_organic_toggle: document.getElementById("sc-tt-brand-org").checked,
            brand_content_toggle: document.getElementById("sc-tt-brand-paid").checked,
            is_aigc: document.getElementById("sc-tt-aigc").checked,
            consent_confirmed: document.getElementById("sc-tt-consent").checked,
            video_duration_seconds: dur ? Number(dur) : null,
          },
        };
      }
      try {
        const res = await api("/api/schedule/create", { method: "POST", body: JSON.stringify(payload) });
        toast(schedIso ? `Scheduled ${res.jobs.length} target(s)!` : `Posted ${res.jobs.length} target(s)!`);
        await loadScheduled(); await loadJobs(); await loadAnalytics();
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("fb-batch-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const cards = Array.from(document.querySelectorAll("#fb-pages-container .page-card")).filter((c) => c.querySelector(".pg-on").checked);
      if (!cards.length) { toast("Select at least one Page.", true); return; }
      const items = cards.map((c) => ({
        page_id: c.dataset.pageId,
        page_name: c.dataset.pageName,
        video_path: c.querySelector(".pg-path").value.trim(),
        title: c.querySelector(".pg-title").value.trim(),
        description: c.querySelector(".pg-desc").value,
        hashtags: c.querySelector(".pg-tags").value.split(",").map((s) => s.trim()).filter(Boolean),
        publish_state: c.querySelector(".pg-state").value,
      }));
      try {
        const res = await api("/api/post/facebook-batch", { method: "POST", body: JSON.stringify({ items }) });
        toast(`Uploaded ${res.results.filter((r) => r.ok).length}/${items.length} Facebook Page(s).`);
        await loadJobs(); await loadAnalytics();
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("yt-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const sel = document.getElementById("yt-channel");
      try {
        await api("/api/post/youtube", {
          method: "POST",
          body: JSON.stringify({
            channel_id: sel.value,
            channel_name: sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : "",
            video_path: document.getElementById("yt-path").value.trim(),
            title: document.getElementById("yt-title").value.trim(),
            description: document.getElementById("yt-desc").value,
            privacy_status: document.getElementById("yt-privacy").value,
            made_for_kids: document.getElementById("yt-kids").checked,
            ai_generated: document.getElementById("yt-ai").checked,
          }),
        });
        toast("YouTube upload finished!"); await loadJobs(); await loadAnalytics();
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("tt-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const sel = document.getElementById("tt-account");
      const dur = document.getElementById("tt-duration").value;
      try {
        await api("/api/post/tiktok-direct", {
          method: "POST",
          body: JSON.stringify({
            open_id: sel.value,
            account_name: sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : "",
            video_path: document.getElementById("tt-path").value.trim(),
            options: {
              title: document.getElementById("tt-title").value,
              privacy_level: document.getElementById("tt-privacy").value,
              allow_comment: document.getElementById("tt-comment").checked,
              allow_duet: document.getElementById("tt-duet").checked,
              allow_stitch: document.getElementById("tt-stitch").checked,
              commercial_content_toggle: document.getElementById("tt-commercial").checked,
              brand_organic_toggle: document.getElementById("tt-brand-org").checked,
              brand_content_toggle: document.getElementById("tt-brand-paid").checked,
              is_aigc: document.getElementById("tt-aigc").checked,
              consent_confirmed: document.getElementById("tt-consent").checked,
              video_duration_seconds: dur ? Number(dur) : null,
            },
          }),
        });
        toast("TikTok Direct Post submitted!"); await loadJobs(); await loadAnalytics();
      } catch (err) { toast(err.message, true); }
    });

    document.addEventListener("click", (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
      if (!btn) return;
      const name = btn.id || (btn.dataset && btn.dataset.tab ? `tab_${btn.dataset.tab}` : "");
      if (!name) return;
      api("/api/telemetry/click", { method: "POST", body: JSON.stringify({ event_name: `click.${name}`, meta: { id: name } }) }).catch(() => {});
    });

    setInterval(() => {
      if (!document.getElementById("panel-schedule").classList.contains("hidden")) loadScheduled().catch(() => {});
      if (!document.getElementById("panel-work").classList.contains("hidden")) loadJobs().catch(() => {});
    }, 5000);
  }

  bind();
  refreshSession().catch((e) => toast(e.message, true, "toast-login"));
})();
