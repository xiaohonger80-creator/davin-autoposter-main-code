/* DAVIN Auth Relay & Admin Panel — pure local JS, textContent only. */
(() => {
  "use strict";

  const I18N = {
    km: {
      authTitle: "ចូលប្រើ DAVIN Autoposter",
      authSubtitle: "Login ដើម្បីភ្ជាប់ YouTube, Facebook Pages និង TikTok ដោយសុវត្ថិភាព។",
      login: "ចូលគណនី",
      register: "បង្កើតគណនី",
      name: "ឈ្មោះបង្ហាញ",
      email: "អ៊ីមែល",
      password: "ពាក្យសម្ងាត់ (យ៉ាងតិច ៨ តួ)",
      logout: "ចាកចេញ",
      myAccounts: "គណនីរបស់ខ្ញុំ",
      adminPanel: "Admin Panel",
      connectTitle: "ភ្ជាប់ Platform ផ្ទាល់ខ្លួន",
      connectDesc: "ក្រោយ Login Facebook ប្រព័ន្ធនឹងទាញបញ្ជី Facebook Pages ទាំងអស់ដោយស្វ័យប្រវត្តិ។",
      refreshFb: "ទាញបញ្ជី FB Pages ឡើងវិញ",
      connectedTitle: "គណនីដែលបានភ្ជាប់",
      fbPagesTitle: "Facebook Pages (Auto-listed)",
      emptyAccounts: "មិនទាន់មានគណនីភ្ជាប់ទេ។",
      emptyPages: "មិនទាន់មាន Facebook Page ទេ។ ចុច Connect Facebook។",
      disconnect: "ផ្ដាច់",
      portalsTitle: "ផ្លូវកាត់ទៅ Developer Portals & HTTPS Redirect URIs",
      usersTitle: "គ្រប់គ្រងអ្នកប្រើប្រាស់",
      onboardingTitle: "តាមដានការបញ្ចូល Tester / Target Users",
      syncMeta: "ទាញបញ្ជី Meta Roles (Read-only)",
      addEntry: "បន្ថែម",
      auditTitle: "Audit Log",
      refresh: "ផ្ទុកឡើងវិញ",
      disable: "បិទ",
      enable: "បើក",
    },
    en: {
      authTitle: "Sign in to DAVIN Autoposter",
      authSubtitle: "Connect your own YouTube, Facebook Pages, and TikTok accounts securely.",
      login: "Login",
      register: "Register",
      name: "Display name",
      email: "Email",
      password: "Password (min 8 chars)",
      logout: "Logout",
      myAccounts: "My Accounts",
      adminPanel: "Admin Panel",
      connectTitle: "Connect Your Platforms",
      connectDesc: "Connecting Facebook automatically lists every Page you manage (paginated).",
      refreshFb: "Refresh FB Pages",
      connectedTitle: "Connected Accounts",
      fbPagesTitle: "Facebook Pages (Auto-listed)",
      emptyAccounts: "No connected accounts yet.",
      emptyPages: "No Facebook Pages yet. Click Connect Facebook.",
      disconnect: "Disconnect",
      portalsTitle: "Developer Portals & HTTPS Redirect URIs",
      usersTitle: "User Management",
      onboardingTitle: "Tester / Target User Onboarding Tracker",
      syncMeta: "Sync Meta Roles (Read-only)",
      addEntry: "Add Entry",
      auditTitle: "Audit Log",
      refresh: "Refresh",
      disable: "Disable",
      enable: "Enable",
    },
  };

  const state = { lang: "km", authMode: "login", me: null };

  function t(k) { return (I18N[state.lang] && I18N[state.lang][k]) || k; }
  function el(tag, attrs, text) {
    const n = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") n.className = v;
        else n.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function toast(msg, err = false) {
    const box = document.getElementById("toast");
    box.textContent = msg;
    box.className = err ? "toast error" : "toast";
    setTimeout(() => box.classList.add("hidden"), 6000);
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({ "X-Davin-Client": "1" }, opts.headers || {});
    if (opts.body && typeof opts.body === "string" && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, Object.assign({ credentials: "same-origin" }, opts, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    return data;
  }

  function applyText() {
    document.documentElement.lang = state.lang;
    document.getElementById("auth-title").textContent = t("authTitle");
    document.getElementById("auth-subtitle").textContent = t("authSubtitle");
    document.getElementById("tab-login").textContent = t("login");
    document.getElementById("tab-register").textContent = t("register");
    document.getElementById("lbl-name").textContent = t("name");
    document.getElementById("lbl-email").textContent = t("email");
    document.getElementById("lbl-password").textContent = t("password");
    document.getElementById("btn-auth-submit").textContent =
      state.authMode === "login" ? t("login") : t("register");
    document.getElementById("btn-logout").textContent = t("logout");
    document.getElementById("nav-my-accounts").textContent = t("myAccounts");
    document.getElementById("nav-admin").textContent = t("adminPanel");
    document.getElementById("h-connect").textContent = t("connectTitle");
    document.getElementById("p-connect-desc").textContent = t("connectDesc");
    document.getElementById("btn-refresh-fb").textContent = t("refreshFb");
    document.getElementById("h-connected-accounts").textContent = t("connectedTitle");
    document.getElementById("h-fb-pages").textContent = t("fbPagesTitle");
    document.getElementById("h-admin-portals").textContent = t("portalsTitle");
    document.getElementById("h-admin-users").textContent = t("usersTitle");
    document.getElementById("h-admin-onboarding").textContent = t("onboardingTitle");
    document.getElementById("btn-sync-meta-roles").textContent = t("syncMeta");
    document.getElementById("btn-ob-add").textContent = t("addEntry");
    document.getElementById("h-admin-audit").textContent = t("auditTitle");
    document.getElementById("btn-admin-refresh").textContent = t("refresh");
  }

  function renderAccounts(data) {
    const accList = document.getElementById("accounts-list");
    clear(accList);
    if (!data.accounts.length) {
      accList.append(el("p", { class: "muted" }, t("emptyAccounts")));
    } else {
      for (const acc of data.accounts) {
        const row = el("div", { class: "item-row" });
        const left = el("div");
        left.append(
          el("strong", null, `${acc.platform.toUpperCase()} — ${acc.display_name}`),
          el("div", { class: "muted" }, `ID: ${acc.external_id} | ${acc.status}`)
        );
        const btn = el("button", { type: "button", class: "danger" }, t("disconnect"));
        btn.addEventListener("click", async () => {
          try {
            await api(`/api/accounts/${acc.id}`, { method: "DELETE" });
            await refreshMe();
          } catch (e) { toast(e.message, true); }
        });
        row.append(left, btn);
        accList.append(row);
      }
    }

    const pagesList = document.getElementById("fb-pages-list");
    clear(pagesList);
    if (!data.facebook_pages.length) {
      pagesList.append(el("p", { class: "muted" }, t("emptyPages")));
    } else {
      for (const pg of data.facebook_pages) {
        const row = el("div", { class: "item-row" });
        const left = el("div");
        left.append(
          el("strong", null, pg.name),
          el("div", { class: "muted" }, `Page ID: ${pg.page_id} | ${pg.category || "-"}`)
        );
        row.append(left, el("span", { class: "pill ok" }, "ready"));
        pagesList.append(row);
      }
    }
  }

  async function refreshMe() {
    try {
      const data = await api("/api/me");
      state.me = data.user;
      document.getElementById("view-auth").classList.add("hidden");
      document.getElementById("view-portal").classList.remove("hidden");
      document.getElementById("btn-logout").classList.remove("hidden");
      document.getElementById("nav-admin").classList.toggle("hidden", data.user.role !== "admin");
      renderAccounts(data);
    } catch {
      state.me = null;
      document.getElementById("view-auth").classList.remove("hidden");
      document.getElementById("view-portal").classList.add("hidden");
      document.getElementById("btn-logout").classList.add("hidden");
    }
  }

  async function loadAdmin() {
    const [ov, users, ob, audit] = await Promise.all([
      api("/api/admin/overview"),
      api("/api/admin/users"),
      api("/api/admin/onboarding"),
      api("/api/admin/audit?limit=50"),
    ]);
    const stats = document.getElementById("admin-stats");
    clear(stats);
    for (const [label, val] of [
      ["Users", ov.stats.total_users],
      ["Active", ov.stats.active_users],
      ["Connected", ov.stats.total_connected_accounts],
      ["FB Pages", ov.stats.total_fb_pages],
    ]) {
      const c = el("div", { class: "stat-card" });
      c.append(el("div", { class: "stat-num" }, String(val)), el("div", { class: "muted" }, label));
      stats.append(c);
    }

    const portals = document.getElementById("admin-portals");
    clear(portals);
    for (const [label, url] of [
      ["Google Consent Screen", ov.portal_links.google_console],
      ["Meta App Roles", ov.portal_links.meta_roles],
      ["TikTok Sandbox Users", ov.portal_links.tiktok_sandbox],
    ]) {
      portals.append(
        el("a", { class: "portal-link", href: url, target: "_blank", rel: "noopener noreferrer" }, label)
      );
    }
    document.getElementById("admin-redirects").textContent = JSON.stringify(ov.redirect_uris, null, 2);

    const uList = document.getElementById("admin-users-list");
    clear(uList);
    for (const u of users.users) {
      const row = el("div", { class: "item-row" });
      const info = el("div");
      info.append(
        el("strong", null, `${u.display_name} (${u.email})`),
        el("div", { class: "muted" },
          `Role: ${u.role} | Accounts: ${u.connected_count} | FB Pages: ${u.fb_page_count} | Quota: ${u.quota_used_today}/${u.daily_quota}`)
      );
      const actions = el("div", { class: "btn-row" });
      const toggle = el(
        "button",
        { type: "button", class: u.is_active ? "danger" : "secondary" },
        u.is_active ? t("disable") : t("enable")
      );
      toggle.addEventListener("click", async () => {
        try {
          await api(`/api/admin/users/${u.id}`, {
            method: "PATCH",
            body: JSON.stringify({ is_active: !u.is_active }),
          });
          await loadAdmin();
        } catch (e) { toast(e.message, true); }
      });
      actions.append(toggle);
      row.append(info, actions);
      uList.append(row);
    }

    const obList = document.getElementById("onboarding-list");
    clear(obList);
    for (const item of ob.items) {
      const row = el("div", { class: "item-row" });
      const info = el("div");
      info.append(
        el("strong", null, `${item.platform.toUpperCase()} — ${item.email}`),
        el("div", { class: "muted" }, `${item.platform_handle || "-"} | ${item.note || ""}`)
      );
      const sel = el("select");
      for (const s of ["pending", "added_in_portal", "connected", "rejected"]) {
        const opt = el("option", { value: s }, s);
        if (s === item.status) opt.selected = true;
        sel.append(opt);
      }
      sel.addEventListener("change", async () => {
        try {
          await api(`/api/admin/onboarding/${item.id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: sel.value }),
          });
          await loadAdmin();
        } catch (e) { toast(e.message, true); }
      });
      row.append(info, sel);
      obList.append(row);
    }

    const auditList = document.getElementById("audit-list");
    clear(auditList);
    for (const e of audit.entries) {
      auditList.append(el("div", null, `${e.created_at} [${e.action}] ${e.target_type}:${e.target_id}`));
    }
    await loadActivity();
  }

  async function loadActivity() {
    const cat = document.getElementById("activity-filter").value;
    const qs = cat ? `?category=${encodeURIComponent(cat)}&limit=150` : "?limit=150";
    const data = await api(`/api/admin/activity${qs}`);
    const alertBox = document.getElementById("activity-alerts");
    clear(alertBox);
    for (const [k, v] of [
      ["Security", data.alerts.security],
      ["File Tamper", data.alerts.file_integrity],
      ["Clicks", data.alerts.ui_click],
      ["Jobs", data.alerts.job],
    ]) {
      const c = el("div", { class: "stat-card" });
      c.append(el("div", { class: "stat-num" }, String(v)), el("div", { class: "muted" }, k));
      alertBox.append(c);
    }
    const list = document.getElementById("activity-list");
    clear(list);
    for (const e of data.entries) {
      const who = e.user_email || "anon";
      list.append(
        el("div", null, `${e.created_at} [${e.category}] ${e.event_name} — ${who} (${e.client_ip}) ${JSON.stringify(e.meta)}`)
      );
    }
  }

  async function startOAuth(platform) {
    try {
      const res = await api(`/api/auth/oauth/${platform}/start`, {
        method: "POST",
        body: JSON.stringify({ mode: "web", rerequest: platform === "facebook" }),
      });
      window.location.assign(res.authorize_url);
    } catch (e) { toast(e.message, true); }
  }

  function bind() {
    document.getElementById("btn-lang-km").addEventListener("click", () => { state.lang = "km"; applyText(); });
    document.getElementById("btn-lang-en").addEventListener("click", () => { state.lang = "en"; applyText(); });
    document.getElementById("tab-login").addEventListener("click", () => {
      state.authMode = "login";
      document.getElementById("tab-login").classList.add("active");
      document.getElementById("tab-register").classList.remove("active");
      document.getElementById("wrap-display-name").classList.add("hidden");
      applyText();
    });
    document.getElementById("tab-register").addEventListener("click", () => {
      state.authMode = "register";
      document.getElementById("tab-register").classList.add("active");
      document.getElementById("tab-login").classList.remove("active");
      document.getElementById("wrap-display-name").classList.remove("hidden");
      applyText();
    });
    document.getElementById("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const email = document.getElementById("f-email").value.trim();
        const password = document.getElementById("f-password").value;
        if (state.authMode === "register") {
          const display_name = document.getElementById("f-name").value.trim() || email;
          await api("/api/auth/register", {
            method: "POST",
            body: JSON.stringify({ email, password, display_name, client_type: "web" }),
          });
        } else {
          await api("/api/auth/login", {
            method: "POST",
            body: JSON.stringify({ email, password, client_type: "web" }),
          });
        }
        await refreshMe();
      } catch (err) { toast(err.message, true); }
    });
    document.getElementById("btn-logout").addEventListener("click", async () => {
      await api("/api/auth/logout", { method: "POST" }).catch(() => {});
      await refreshMe();
    });
    document.getElementById("nav-my-accounts").addEventListener("click", () => {
      document.getElementById("nav-my-accounts").classList.add("active");
      document.getElementById("nav-admin").classList.remove("active");
      document.getElementById("panel-my-accounts").classList.remove("hidden");
      document.getElementById("panel-admin").classList.add("hidden");
    });
    document.getElementById("nav-admin").addEventListener("click", async () => {
      document.getElementById("nav-admin").classList.add("active");
      document.getElementById("nav-my-accounts").classList.remove("active");
      document.getElementById("panel-admin").classList.remove("hidden");
      document.getElementById("panel-my-accounts").classList.add("hidden");
      await loadAdmin().catch((e) => toast(e.message, true));
    });
    document.getElementById("btn-conn-yt").addEventListener("click", () => startOAuth("youtube"));
    document.getElementById("btn-conn-fb").addEventListener("click", () => startOAuth("facebook"));
    document.getElementById("btn-conn-tt").addEventListener("click", () => startOAuth("tiktok"));
    document.getElementById("btn-refresh-fb").addEventListener("click", async () => {
      try {
        await api("/api/facebook/pages/refresh", { method: "POST" });
        await refreshMe();
        toast("Refreshed FB Pages!");
      } catch (e) { toast(e.message, true); }
    });
    document.getElementById("btn-admin-refresh").addEventListener("click", () =>
      loadAdmin().catch((e) => toast(e.message, true))
    );
    document.getElementById("activity-filter").addEventListener("change", () =>
      loadActivity().catch((e) => toast(e.message, true))
    );
    document.getElementById("btn-sync-meta-roles").addEventListener("click", async () => {
      try {
        const res = await api("/api/admin/meta-roles");
        const box = document.getElementById("meta-roles-box");
        box.textContent = `${res.note} (${res.roles.length} roles found)`;
        box.classList.remove("hidden");
      } catch (e) { toast(e.message, true); }
    });
    document.getElementById("onboarding-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/admin/onboarding", {
          method: "POST",
          body: JSON.stringify({
            email: document.getElementById("ob-email").value.trim(),
            platform: document.getElementById("ob-platform").value,
            platform_handle: document.getElementById("ob-handle").value.trim(),
            note: document.getElementById("ob-note").value.trim(),
            status: "pending",
          }),
        });
        document.getElementById("ob-email").value = "";
        document.getElementById("ob-handle").value = "";
        document.getElementById("ob-note").value = "";
        await loadAdmin();
      } catch (err) { toast(err.message, true); }
    });
  }

  async function init() {
    applyText();
    bind();
    try {
      const h = await api("/api/health");
      document.getElementById("server-status").textContent = h.status === "ok" ? "OK" : "ERR";
    } catch {
      document.getElementById("server-status").textContent = "ERR";
    }
    await refreshMe();
  }
  init();
})();
