(function () {
  "use strict";

  const AUTHORS_PAGE_SIZE = 24;
  const AUTHOR_DETAIL_PAGE_SIZE = 48;

  const state = {
    view: "sync",
    status: null,
    settings: null,
    sse: null,
    authorsStartPage: 0,
    authorsEndPage: -1,
    authorsTotal: 0,
    authorsStarredTotal: 0,
    authorsHasMore: false,
    authorsLoading: false,
    authorsReqSeq: 0,
    authorsSort: "recent",
    authorsQuery: "",
    authorsStarredOnly: false,
    authorsSeed: Math.floor(Math.random() * 1_000_000_000) + 1,
    authorsScrollY: 0,
    currentAuthorId: null,
    currentAuthorStarred: false,
    authorDetailStartPage: 0,
    authorDetailEndPage: -1,
    authorDetailTotal: 0,
    authorDetailHasMore: false,
    authorDetailLoading: false,
    authorDetailReqSeq: 0,
    authorDetailKind: "",
    authorDetailMedia: [],
    authorDetailAuthorId: null,
    lightboxIndex: -1,
    pendingLightboxIndex: null,
    failuresPage: 0,
    failuresState: "failed",
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function scrollToTop() {
    window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? "auto" : "smooth" });
  }

  function fmtTime(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtBytes(bytes) {
    if (bytes == null) return "-";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function toast(msg, isError = false) {
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " err" : "");
    el.textContent = msg;
    $("toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    if (resp.status === 401) {
      $("auth-overlay").classList.remove("hidden");
      throw new Error("需要访问密码登录");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  // ---- Auth ----
  async function checkAuthAndBoot() {
    const auth = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
    if (auth.password_required) {
      $("logout-btn").classList.remove("hidden");
    } else {
      $("logout-btn").classList.add("hidden");
    }
    if (auth.password_required && !auth.authenticated) {
      $("auth-overlay").classList.remove("hidden");
      return;
    }
    $("auth-overlay").classList.add("hidden");
    await bootDashboard();
  }

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("auth-error");
    errEl.classList.add("hidden");
    try {
      await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password: $("auth-password-input").value }),
      });
      $("auth-password-input").value = "";
      $("auth-overlay").classList.add("hidden");
      await bootDashboard();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    $("auth-overlay").classList.remove("hidden");
  });

  // ---- Boot & SSE ----
  function parseRoute() {
    const raw = window.location.hash.replace(/^#\/?/, "");
    const parts = raw.split("/").filter(Boolean).map((part) => decodeURIComponent(part));
    const view = ["sync", "authors", "runs", "maintenance"].includes(parts[0]) ? parts[0] : "sync";
    const authorId = view === "authors" && parts[1] ? parts[1] : null;
    const mediaIndex =
      authorId && parts[2] === "media" && /^\d+$/.test(parts[3] || "") ? Number(parts[3]) : null;
    return { view, authorId, mediaIndex };
  }

  function currentRoute() {
    return {
      view: state.view,
      authorId: state.currentAuthorId || null,
      lightbox: state.lightboxIndex >= 0 ? state.lightboxIndex : null,
    };
  }

  function routePath(route) {
    if (route.view !== "authors") return `#/${route.view}`;
    if (!route.authorId) return "#/authors";
    const base = `#/authors/${encodeURIComponent(route.authorId)}`;
    return route.lightbox == null ? base : `${base}/media/${route.lightbox}`;
  }

  function syncRoute() {
    history.replaceState(currentRoute(), "", routePath(currentRoute()));
  }

  function pushRoute() {
    history.pushState(currentRoute(), "", routePath(currentRoute()));
  }

  async function bootDashboard() {
    // Paint the routed view before the settings/status round-trips: the
    // settings endpoint probes scheduled-task state and can take seconds.
    connectSSE();
    const route = parseRoute();
    state.view = route.view;
    if (route.authorId) {
      state.currentAuthorId = route.authorId;
      state.pendingLightboxIndex = route.mediaIndex;
    }
    switchView(state.view);
    syncRoute();
    await Promise.all([loadSettings(), loadStatus()]);
  }

  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource("/api/events");
    state.sse = es;
    es.addEventListener("open", () => {
      $("sse-indicator").textContent = "实时连接";
      $("sse-indicator").className = "pill pill-ok";
    });
    es.addEventListener("error", () => {
      $("sse-indicator").textContent = "重连中…";
      $("sse-indicator").className = "pill pill-warn";
    });
    es.addEventListener("status", (evt) => {
      try {
        applyStatus(JSON.parse(evt.data));
      } catch (_) {}
    });
    es.addEventListener("log", (evt) => {
      try {
        const { line } = JSON.parse(evt.data);
        appendLogLine(line);
      } catch (_) {}
    });
  }

  function appendLogLine(line) {
    const box = $("log-terminal");
    box.textContent += (box.textContent ? "\n" : "") + line;
    const lines = box.textContent.split("\n");
    if (lines.length > 500) {
      box.textContent = lines.slice(-400).join("\n");
    }
    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  async function loadStatus() {
    const status = await api("/api/status");
    applyStatus(status);
  }

  function applyStatus(status) {
    state.status = status;
    const busy = Boolean(status.busy);
    $("btn-sync-inc").disabled = busy;
    $("btn-sync-deep").disabled = busy;
    $("btn-cancel-task").disabled = !busy;
    $("btn-open-cookie-modal").disabled = busy;
    $("btn-clear-session").disabled = busy;
    $("btn-retry-failed").disabled = busy || !(status.insights && status.insights.failed_count > 0);
    $("btn-backup-db").disabled = busy;
    $("btn-verify-db").disabled = busy;
    $("login-verify-btn").disabled = busy;

    $("header-session-badge").textContent = status.login_paused
      ? "等待 Firefox 登录"
      : status.has_session
        ? status.login_source === "firefox" && status.firefox_account_screen_name
          ? `会话：@${status.firefox_account_screen_name}`
          : "会话已就绪"
        : "尚未配置登录";
    $("header-session-badge").className =
      "pill " + (status.has_session && !status.login_paused ? "pill-ok" : "pill-warn");

    const sourceError =
      status.login_source === "firefox" ? status.cookie_source_error || "" : "";
    if (status.login_paused || sourceError) {
      $("login-banner").classList.remove("hidden");
      $("login-banner-title").textContent = status.login_paused
        ? "Firefox 登录态失效 · 等待重新登录"
        : "Firefox 登录来源不可用 · 已停止归档";
      $("login-banner-reason").textContent = status.login_paused
        ? status.login_pause_reason || "请在 Firefox 中重新登录 x.com，程序会自动恢复。"
        : sourceError;
    } else {
      $("login-banner").classList.add("hidden");
    }

    if (status.risk_paused) {
      $("header-auto-badge").textContent = "风控已熔断";
      $("header-auto-badge").className = "pill pill-danger";
      $("risk-banner").classList.remove("hidden");
      $("risk-banner-reason").textContent = status.risk_pause_reason || "X 返回受限信号，请核查账号或更新 Cookie。";
      $("risk-import-btn").textContent =
        status.login_source === "firefox" ? "重新读取 Firefox 登录" : "重新导入 Cookie";
    } else {
      $("risk-banner").classList.add("hidden");
      if (status.login_paused) {
        $("header-auto-badge").textContent = "等待登录恢复";
        $("header-auto-badge").className = "pill pill-warn";
      } else if (status.auto_enabled) {
        $("header-auto-badge").textContent = status.in_quiet_hours ? "夜间静默中" : "自动同步已开启";
        $("header-auto-badge").className = "pill " + (status.in_quiet_hours ? "pill-warn" : "pill-ok");
      } else {
        $("header-auto-badge").textContent = "仅手动同步";
        $("header-auto-badge").className = "pill pill-muted";
      }
    }

    const dot = $("status-dot");
    if (status.risk_paused) {
      dot.className = "dot dot-danger";
      $("status-title").textContent = "风控暂停";
      $("status-detail").textContent = status.risk_pause_reason || "已停止自动请求以保护账号";
    } else if (busy && status.active_task) {
      dot.className = "dot dot-busy";
      $("status-title").textContent = status.active_task.label;
      $("status-detail").textContent = status.active_task.automatic ? "后台子进程正在增量检查…" : "独立子进程正在执行任务…";
    } else if (status.login_paused) {
      dot.className = "dot dot-danger";
      $("status-title").textContent = "等待 Firefox 登录";
      $("status-detail").textContent =
        status.login_pause_reason || "检测到 Firefox 重新登录后会自动恢复自动同步";
    } else if (status.login_source === "firefox" && status.cookie_source_error) {
      dot.className = "dot dot-danger";
      $("status-title").textContent = "Firefox 登录来源不可用";
      $("status-detail").textContent = status.cookie_source_error;
    } else {
      dot.className = "dot dot-idle";
      $("status-title").textContent = "服务运行中";
      $("status-detail").textContent = status.last_summary
        ? `最近任务：${status.last_summary.label}（${status.last_summary.outcome}）`
        : "等待下一次手动或定时同步";
    }
    $("status-next").textContent = status.next_auto_run ? `下次检查：${fmtTime(status.next_auto_run)}` : "";

    if (Array.isArray(status.logs) && !$("log-terminal").textContent) {
      $("log-terminal").textContent = status.logs.join("\n");
      if ($("log-autoscroll").checked) {
        $("log-terminal").scrollTop = $("log-terminal").scrollHeight;
      }
    }

    if (state.view === "runs") renderRunsFromInsights(status.insights);
    if (state.view === "maintenance" && !busy) loadMaintenance();
    renderUpdateInfo(status.update, status.version);
    syncCookieSourceUi();
  }

  function renderUpdateInfo(update, version) {
    const currentVersion = (update && update.current_version) || version || "";
    const brandVer = $("brand-version");
    if (brandVer) {
      brandVer.textContent = currentVersion ? `· v${currentVersion}` : "";
    }

    const badge = $("header-update-badge");
    if (badge) {
      if (update && update.has_update && update.latest_version) {
        badge.textContent = `发现新版本 v${update.latest_version}`;
        badge.classList.remove("hidden");
      } else {
        badge.classList.add("hidden");
      }
    }

    const summaryEl = $("update-summary");
    const notesWrap = $("update-notes-wrap");
    const metaEl = $("update-release-meta");
    const notesEl = $("update-notes");
    const dlLink = $("update-download-link");
    const releasesLink = $("update-releases-link");
    if (!summaryEl) return;

    if (releasesLink && update && update.releases_url) {
      releasesLink.href = update.releases_url;
    }

    const verLabel = currentVersion ? `v${currentVersion}` : "未知版本";
    const status = update ? update.status : "unchecked";

    if (status === "update_available") {
      summaryEl.textContent = `当前 ${verLabel} → 发现新版本 v${update.latest_version}（${update.published_at ? fmtTime(update.published_at) : "GitHub Release"}）`;
      summaryEl.classList.remove("muted");
      if (dlLink) {
        dlLink.href = update.release_url || update.releases_url || "#";
        dlLink.classList.remove("hidden");
      }
      const notes = (update.release_notes || "").trim();
      if (notes && notesWrap && notesEl && metaEl) {
        metaEl.textContent = update.release_name || update.tag_name || "";
        notesEl.textContent = notes;
        notesWrap.classList.remove("hidden");
      } else if (notesWrap) {
        notesWrap.classList.add("hidden");
      }
    } else {
      summaryEl.classList.add("muted");
      if (dlLink) dlLink.classList.add("hidden");
      if (notesWrap) notesWrap.classList.add("hidden");
      if (status === "up_to_date") {
        const checkedNote = update.checked_at ? `（上次检查 ${fmtTime(update.checked_at)}）` : "";
        summaryEl.textContent = `当前 ${verLabel} 已是最新版本${checkedNote}`;
      } else if (status === "error") {
        summaryEl.textContent = `当前 ${verLabel} · ${update.error || "检查更新失败"}`;
      } else {
        summaryEl.textContent = `当前 ${verLabel} · 尚未检查更新`;
      }
    }
  }

  // ---- Settings ----
  function selectedCookieSource() {
    const checked = document.querySelector('input[name="cookie-source"]:checked');
    return checked ? checked.value : "manual";
  }

  function setCookieSource(value) {
    const target = value === "firefox" ? $("source-firefox") : $("source-manual");
    if (target) target.checked = true;
  }

  function syncCookieSourceUi() {
    const firefox = selectedCookieSource() === "firefox";
    $("firefox-path-field").classList.toggle("hidden", !firefox);
    $("btn-verify-firefox").disabled = Boolean((state.status || {}).busy);
    const status = state.status || {};
    const settings = state.settings || {};
    const bound =
      status.login_source === "firefox"
        ? status.firefox_account_screen_name || ""
        : settings.firefox_account_screen_name || "";
    let hint = "";
    if (!firefox) {
      hint = status.has_session
        ? "当前使用本机保存的 Cookie 会话；失效后点击“导入 Cookie”重新导入。"
        : "尚未导入 Cookie：点击“导入 Cookie”建立会话，导入后长期复用。";
    } else if (status.cookie_source_error) {
      hint = `登录来源不可用：${status.cookie_source_error}`;
    } else if (bound) {
      hint = `已绑定 @${bound}；每次同步前自动读取该 profile 的 cookies.sqlite（只读副本）。`;
    } else {
      hint = "尚未绑定账号：点击“读取并校验”，或直接开始同步由程序自动校验。";
    }
    const savedSource = settings.cookie_source === "firefox" ? "firefox" : "manual";
    if (firefox !== (savedSource === "firefox")) {
      hint += "（该选择尚未保存，点击“保存全部设置”生效）";
    }
    $("login-source-hint").textContent = hint;
  }

  async function loadSettings() {
    const s = await api("/api/settings");
    state.settings = s;
    $("set-output-dir").value = s.output_dir || "";
    $("set-username").value = s.username || "";
    setCookieSource(s.cookie_source === "firefox" ? "firefox" : "manual");
    $("set-firefox-path").value = s.firefox_profile_path || "";
    syncCookieSourceUi();
    $("set-max-posts").value = s.max_posts ?? 100;
    $("set-early-stop").value = s.early_stop_consecutive ?? 10;
    $("set-auto-enabled").checked = Boolean(s.auto_enabled);
    $("set-interval").value = String(s.interval_minutes || 90);
    $("set-jitter").value = String(s.jitter_ratio ?? 0.25);
    $("set-quiet-enabled").checked = Boolean(s.quiet_hours_enabled);
    $("set-quiet-start").value = s.quiet_start || "01:00";
    $("set-quiet-end").value = s.quiet_end || "08:00";
    $("set-proxy").value = s.proxy_url || "";
    $("set-timeout").value = s.run_timeout_seconds || 1800;
    $("set-webhook").value = s.webhook_url || "";
    $("set-password").value = "";
    $("btn-clear-password").disabled = !s.has_password;
    $("set-autostart").checked = Boolean(s.autostart_enabled);
    const logonType = s.autostart_logon_type || "";
    const trayReady = Boolean(s.tray_autostart_registered);
    $("autostart-hint").textContent = !s.autostart_enabled
      ? "当前未开启开机自动启动。"
      : logonType === "S4U"
        ? `已开启（S4U）：开机即运行，无需任何用户登录；${trayReady ? "登录后显示托盘图标" : "托盘任务未注册，仅服务自启"}`
        : "已开启，但当前账户缺少 S4U 权限，仅在用户登录后运行。";
  }

  $("set-autostart").addEventListener("change", async (e) => {
    const enabled = e.target.checked;
    e.target.disabled = true;
    try {
      const res = await api("/api/autostart", {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      });
      toast(res.message);
      await loadSettings();
      await loadStatus();
    } catch (err) {
      e.target.checked = !enabled;
      toast(err.message, true);
    } finally {
      e.target.disabled = false;
    }
  });

  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      output_dir: $("set-output-dir").value.trim(),
      username: $("set-username").value.trim(),
      cookie_source: selectedCookieSource(),
      firefox_profile_path: $("set-firefox-path").value.trim(),
      max_posts: Number($("set-max-posts").value || 100),
      early_stop_consecutive: Number($("set-early-stop").value || 10),
      auto_enabled: $("set-auto-enabled").checked,
      interval_minutes: Number($("set-interval").value),
      jitter_ratio: Number($("set-jitter").value),
      quiet_hours_enabled: $("set-quiet-enabled").checked,
      quiet_start: $("set-quiet-start").value || "01:00",
      quiet_end: $("set-quiet-end").value || "08:00",
      proxy_url: $("set-proxy").value.trim(),
      run_timeout_seconds: Number($("set-timeout").value || 1800),
      webhook_url: $("set-webhook").value.trim(),
    };
    const newPwd = $("set-password").value;
    if (newPwd) payload.access_password = newPwd;
    try {
      await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
      toast("设置已保存");
      await loadSettings();
      await loadStatus();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-clear-password").addEventListener("click", async () => {
    if (!confirm("确定移除局域网访问密码吗？移除后同网段设备可直接打开控制台。")) return;
    try {
      await api("/api/settings", { method: "PUT", body: JSON.stringify({ access_password: "__CLEAR__" }) });
      toast("已移除访问密码");
      await loadSettings();
      await checkAuthAndBoot();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-test-webhook").addEventListener("click", async () => {
    try {
      const res = await api("/api/webhook/test", {
        method: "POST",
        body: JSON.stringify({
          webhook_url: $("set-webhook").value.trim(),
          proxy_url: $("set-proxy").value.trim(),
        }),
      });
      toast(`Webhook 测试成功：${res.detail}`);
    } catch (err) {
      toast(err.message, true);
    }
  });

  // ---- Actions ----
  $("btn-sync-inc").addEventListener("click", async () => {
    try {
      await api("/api/actions/sync", { method: "POST", body: JSON.stringify({ mode: "incremental" }) });
      toast("已启动日常增量同步");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-sync-deep").addEventListener("click", () => {
    $("deep-sync-modal").classList.remove("hidden");
  });

  $("btn-start-deep-sync").addEventListener("click", async () => {
    const maxPosts = Number($("deep-max-posts").value || 0);
    if (maxPosts === 0 && !confirm("设为 0 将滚动全部历史点赞，请求量较大，确认继续？")) return;
    $("deep-sync-modal").classList.add("hidden");
    try {
      await api("/api/actions/sync", {
        method: "POST",
        body: JSON.stringify({ mode: "deep", max_posts: maxPosts }),
      });
      toast("已启动深度补扫");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-cancel-task").addEventListener("click", async () => {
    try {
      await api("/api/actions/cancel", { method: "POST", body: "{}" });
      toast("已发送取消信号");
    } catch (err) {
      toast(err.message, true);
    }
  });

  const openCookieModal = () => {
    setCookieSource("manual");
    syncCookieSourceUi();
    $("cookie-textarea").value = "";
    $("cookie-modal").classList.remove("hidden");
  };
  $("btn-open-cookie-modal").addEventListener("click", openCookieModal);
  $("risk-import-btn").addEventListener("click", () => {
    if (selectedCookieSource() === "firefox") {
      startFirefoxVerify();
    } else {
      openCookieModal();
    }
  });

  document.querySelectorAll('input[name="cookie-source"]').forEach((el) => {
    el.addEventListener("change", syncCookieSourceUi);
  });

  async function startFirefoxVerify() {
    try {
      setCookieSource("firefox");
      syncCookieSourceUi();
      // Persist the source/path first so the worker reads the same values the
      // user just typed, even before the whole settings form is submitted.
      const saved = await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({
          username: $("set-username").value.trim(),
          cookie_source: "firefox",
          firefox_profile_path: $("set-firefox-path").value.trim(),
        }),
      });
      state.settings = saved;
      syncCookieSourceUi();
      await api("/api/actions/verify-firefox", { method: "POST", body: "{}" });
      toast("正在后台读取 Firefox Cookie 并校验账号…");
    } catch (err) {
      toast(err.message, true);
    }
  }
  $("btn-verify-firefox").addEventListener("click", startFirefoxVerify);
  $("login-verify-btn").addEventListener("click", startFirefoxVerify);

  $("btn-submit-cookie").addEventListener("click", async () => {
    try {
      // Importing is the manual source's own entry point: switch to it so the
      // next sync keeps using the pasted session instead of Firefox.
      setCookieSource("manual");
      syncCookieSourceUi();
      await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({ cookie_source: "manual" }),
      });
      state.settings = { ...(state.settings || {}), cookie_source: "manual" };
      syncCookieSourceUi();
      await api("/api/actions/import-cookie", {
        method: "POST",
        body: JSON.stringify({
          cookie_text: $("cookie-textarea").value,
          username: $("set-username").value.trim(),
        }),
      });
      $("cookie-modal").classList.add("hidden");
      toast("正在后台验证并导入 Cookie…");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-clear-session").addEventListener("click", async () => {
    const firefox = selectedCookieSource() === "firefox";
    const message = firefox
      ? "确定清除本机 X 登录会话吗？Firefox profile 不会被修改，下次同步会重新读取。"
      : "确定清除本机 X 登录会话吗？之后需重新粘贴 Cookie。";
    if (!confirm(message)) return;
    try {
      await api("/api/actions/clear-session", { method: "POST", body: "{}" });
      toast("已清除登录会话");
      await loadStatus();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("risk-clear-btn").addEventListener("click", async () => {
    try {
      await api("/api/actions/clear-risk-pause", { method: "POST", body: "{}" });
      toast("已解除风控暂停告警");
    } catch (err) {
      toast(err.message, true);
    }
  });

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $(btn.getAttribute("data-close-modal")).classList.add("hidden");
    });
  });

  // ---- Navigation ----
  function switchView(view, options = {}) {
    state.view = view;
    document.querySelectorAll(".nav-pill").forEach((el) => {
      el.classList.toggle("active", el.dataset.view === view);
    });
    document.querySelectorAll(".view").forEach((el) => {
      el.classList.toggle("hidden", el.id !== `view-${view}`);
    });
    if (view === "authors") {
      if (state.currentAuthorId) {
        if (!options.skipAuthorLoad && state.authorDetailEndPage < 0) loadAuthorDetailReset(0);
      } else if (state.authorsEndPage < 0) {
        loadAuthorsReset(0);
      }
    } else if (view === "runs") {
      loadRuns();
    } else if (view === "maintenance") {
      loadMaintenance();
    }
  }

  document.querySelectorAll(".nav-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const view = btn.dataset.view;
      const leavingDetail = view === "authors" && state.currentAuthorId;
      if (view === state.view && !leavingDetail) return;
      if (state.currentAuthorId) backToAuthorList();
      switchView(view);
      pushRoute();
    });
  });

  let lastPopstateAt = 0;

  function applyRoute(route) {
    if (state.lightboxIndex >= 0) closeLightboxNow();
    if (route.authorId) {
      const changed =
        route.authorId !== state.currentAuthorId || route.authorId !== state.authorDetailAuthorId;
      state.currentAuthorId = route.authorId;
      const needsLoad = changed || state.authorDetailEndPage < 0;
      if (state.view !== "authors") switchView("authors", { skipAuthorLoad: true });
      if (needsLoad) {
        state.pendingLightboxIndex = route.lightbox;
        loadAuthorDetailReset(0);
      } else if (route.lightbox != null) {
        state.pendingLightboxIndex = null;
        if (!showLightboxAt(route.lightbox)) state.pendingLightboxIndex = route.lightbox;
      }
      return;
    }
    if (state.currentAuthorId) backToAuthorList();
    switchView(route.view || "sync");
  }

  window.addEventListener("popstate", (event) => {
    lastPopstateAt = Date.now();
    applyRoute(event.state || parseRoute());
  });

  window.addEventListener("hashchange", () => {
    if (Date.now() - lastPopstateAt < 100) return;
    if (history.state && routePath(history.state) === location.hash) return;
    applyRoute(parseRoute());
  });

  // ---- Authors Gallery & Detail ----
  let searchTimer = null;
  $("author-search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.authorsQuery = e.target.value;
      loadAuthorsReset(0);
    }, 300);
  });

  $("author-sort").addEventListener("change", (e) => {
    state.authorsSort = e.target.value;
    if (state.authorsSort === "random") {
      state.authorsSeed = Math.floor(Math.random() * 1_000_000_000) + 1;
    }
    loadAuthorsReset(0);
  });

  $("btn-random-shuffle").addEventListener("click", () => {
    state.authorsSort = "random";
    $("author-sort").value = "random";
    state.authorsSeed = Math.floor(Math.random() * 1_000_000_000) + 1;
    loadAuthorsReset(0);
    scrollToTop();
  });

  $("btn-starred-filter").addEventListener("click", () => {
    state.authorsStarredOnly = !state.authorsStarredOnly;
    updateStarredFilterButton();
    loadAuthorsReset(0);
  });

  $("btn-refresh-authors").addEventListener("click", () => loadAuthorsReset(state.authorsStartPage));
  $("btn-authors-prev").addEventListener("click", loadPrevAuthorsPage);
  $("btn-authors-more").addEventListener("click", loadNextAuthorsPage);
  $("btn-authors-top").addEventListener("click", scrollToTop);
  $("btn-detail-prev").addEventListener("click", loadPrevAuthorDetailPage);
  $("btn-detail-more").addEventListener("click", loadNextAuthorDetailPage);
  $("btn-detail-top").addEventListener("click", scrollToTop);

  $("authors-jump-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const totalPages = Math.max(1, Math.ceil((state.authorsTotal || 0) / AUTHORS_PAGE_SIZE));
    const raw = Number($("authors-jump-input").value);
    if (!Number.isFinite(raw) || raw < 1) {
      toast(`请输入 1 到 ${totalPages} 之间的页码`, true);
      return;
    }
    const targetPage = Math.min(totalPages, Math.max(1, Math.floor(raw)));
    $("authors-jump-input").value = String(targetPage);
    loadAuthorsReset(targetPage - 1);
    scrollToTop();
  });

  $("detail-jump-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const totalPages = Math.max(1, Math.ceil((state.authorDetailTotal || 0) / AUTHOR_DETAIL_PAGE_SIZE));
    const raw = Number($("detail-jump-input").value);
    if (!Number.isFinite(raw) || raw < 1) {
      toast(`请输入 1 到 ${totalPages} 之间的页码`, true);
      return;
    }
    const targetPage = Math.min(totalPages, Math.max(1, Math.floor(raw)));
    $("detail-jump-input").value = String(targetPage);
    loadAuthorDetailReset(targetPage - 1);
    scrollToTop();
  });

  function updateStarredFilterButton() {
    const btn = $("btn-starred-filter");
    const count = state.authorsStarredTotal || 0;
    btn.textContent = `${state.authorsStarredOnly ? "★" : "☆"} 仅看星标 (${count})`;
    btn.classList.toggle("btn-starred-active", state.authorsStarredOnly);
  }

  // Render only the first cover eagerly. The remaining three are attached
  // after first paint so a gallery page is not gated on ~96 image requests.
  function collageSlotsHtml(a, eagerFirstCover) {
    const covers = a.covers || [];
    return [0, 1, 2, 3]
      .map((i) => {
        const c = covers[i];
        if (!c) return `<div class="collage-slot"></div>`;
        if (c.kind === "video") {
          return `<div class="collage-slot collage-video" data-video-src="${esc(c.rel_path)}"></div>`;
        }
        if (i > 0) return `<div class="collage-slot" data-defer-src="${esc(c.rel_path)}"></div>`;
        const priority = eagerFirstCover
          ? ' loading="eager" fetchpriority="high"'
          : ' loading="lazy"';
        return `<div class="collage-slot"><img src="/media/thumb?path=${encodeURIComponent(c.rel_path)}" alt="" decoding="async"${priority} /></div>`;
      })
      .join("");
  }

  let deferredObserver = null;
  function hydrateDeferredCovers(root) {
    const slots = root.querySelectorAll("[data-defer-src]");
    if (!slots.length) return;
    const attach = (el) => {
      const src = el.getAttribute("data-defer-src");
      if (!src) return;
      el.removeAttribute("data-defer-src");
      const img = document.createElement("img");
      img.loading = "lazy";
      img.decoding = "async";
      img.alt = "";
      img.src = `/media/thumb?path=${encodeURIComponent(src)}`;
      el.appendChild(img);
    };
    if (!("IntersectionObserver" in window)) {
      slots.forEach(attach);
      return;
    }
    if (!deferredObserver) {
      deferredObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (!entry.isIntersecting) return;
            deferredObserver.unobserve(entry.target);
            attach(entry.target);
          });
        },
        { rootMargin: "600px 0px" }
      );
    }
    slots.forEach((el) => deferredObserver.observe(el));
  }

  // Videos get a real frame as their cover by attaching a muted <video> once
  // the tile approaches the viewport; no server-side transcoding required.
  // Frame zero is usually a black leader, a fade-in or a title card, so the
  // cover is taken a quarter of the way into the clip instead.
  const PREVIEW_SEEK_RATIO = 0.25;

  function attachVideoPreview(el) {
    const rel = el.getAttribute("data-video-src");
    if (!rel) return;
    el.removeAttribute("data-video-src");
    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.preload = "metadata";
    video.tabIndex = -1;
    video.setAttribute("aria-hidden", "true");
    video.addEventListener("loadedmetadata", () => {
      const duration = video.duration;
      if (!Number.isFinite(duration) || duration <= 0) return;
      // Stay just short of the end so the last frame is never requested.
      video.currentTime = Math.min(duration * PREVIEW_SEEK_RATIO, Math.max(0, duration - 0.05));
    });
    video.addEventListener("loadeddata", () => el.classList.add("video-preview-ready"));
    video.src = `/media/file?path=${encodeURIComponent(rel)}`;
    el.prepend(video);
  }

  let videoPreviewObserver = null;
  function hydrateVideoPreviews(root) {
    const slots = root.querySelectorAll("[data-video-src]");
    if (!slots.length) return;
    if (!("IntersectionObserver" in window)) {
      slots.forEach(attachVideoPreview);
      return;
    }
    if (!videoPreviewObserver) {
      videoPreviewObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (!entry.isIntersecting) return;
            videoPreviewObserver.unobserve(entry.target);
            attachVideoPreview(entry.target);
          });
        },
        { rootMargin: "300px 0px" }
      );
    }
    slots.forEach((el) => videoPreviewObserver.observe(el));
  }

  function renderAuthorCardHtml(a, eagerFirstCover) {
    const title = a.author_alias || a.author_name || `@${a.author_handle}`;
    const covers = a.covers || [];
    const starred = Boolean(a.is_starred);
    const slots = collageSlotsHtml(a, eagerFirstCover);
    return `
      <div class="author-card" data-author-id="${esc(a.author_id)}">
        <button type="button" class="author-star-btn ${starred ? "starred" : ""}" data-star-id="${esc(a.author_id)}" data-starred="${starred ? "1" : "0"}" title="${starred ? "取消星标" : "星标此作者"}">${starred ? "★" : "☆"}</button>
        <div class="author-collage">${slots}</div>
        <div class="author-card-body">
          <div class="author-card-name">${esc(title)}</div>
          <div class="author-card-handle">@${esc(a.author_handle || "unknown")}</div>
          <div class="author-card-counts">
            <span>${a.posts_count || 0} 帖</span>
            <span>${a.media_count || 0} 媒体</span>
            <span>${fmtTime(a.last_seen_at)}</span>
          </div>
        </div>
      </div>
    `;
  }

  function updateAuthorsChrome() {
    const total = state.authorsTotal || 0;
    const totalPages = Math.max(1, Math.ceil(total / AUTHORS_PAGE_SIZE));
    $("author-total-pill").textContent = `${total} 位作者`;
    updateStarredFilterButton();
    if (total === 0) {
      $("authors-range-info").textContent = "暂无匹配作者";
    } else if (state.authorsStartPage === state.authorsEndPage) {
      $("authors-range-info").textContent = `第 ${state.authorsStartPage + 1} / ${totalPages} 页（共 ${total} 位）`;
    } else {
      $("authors-range-info").textContent = `已加载第 ${state.authorsStartPage + 1}–${Math.max(state.authorsStartPage, state.authorsEndPage) + 1} / ${totalPages} 页（共 ${total} 位）`;
    }
    $("authors-jump-input").max = String(totalPages);
    $("authors-prev-wrap").classList.toggle("hidden", state.authorsStartPage <= 0);
    $("btn-authors-more").classList.toggle("hidden", !state.authorsHasMore || state.authorsLoading);
    if (state.authorsLoading) {
      $("authors-stream-status").textContent = "正在加载作者…";
    } else if (!total) {
      $("authors-stream-status").textContent = "";
    } else if (state.authorsHasMore) {
      $("authors-stream-status").textContent = "向下滚动自动加载更多…";
    } else {
      $("authors-stream-status").textContent = "已加载至最后一页";
    }
  }

  async function loadAuthorsReset(startPage = 0) {
    $("authors-list-view").classList.remove("hidden");
    $("author-detail-view").classList.add("hidden");
    state.authorsReqSeq += 1;
    state.authorsStartPage = Math.max(0, startPage);
    state.authorsEndPage = state.authorsStartPage - 1;
    state.authorsHasMore = false;
    $("authors-grid").innerHTML = "";
    await fetchAuthorsPage(state.authorsStartPage, "replace");
  }

  async function loadNextAuthorsPage() {
    if (state.authorsLoading || !state.authorsHasMore || state.view !== "authors" || state.currentAuthorId) {
      return;
    }
    await fetchAuthorsPage(state.authorsEndPage + 1, "append");
  }

  async function loadPrevAuthorsPage() {
    if (state.authorsLoading || state.authorsStartPage <= 0) return;
    await fetchAuthorsPage(state.authorsStartPage - 1, "prepend");
  }

  async function fetchAuthorsPage(pageIndex, mode) {
    const seq = state.authorsReqSeq;
    state.authorsLoading = true;
    updateAuthorsChrome();
    const params = new URLSearchParams({
      q: state.authorsQuery,
      sort: state.authorsSort,
      limit: String(AUTHORS_PAGE_SIZE),
      offset: String(pageIndex * AUTHORS_PAGE_SIZE),
    });
    if (state.authorsStarredOnly) params.set("starred_only", "1");
    if (state.authorsSort === "random") params.set("seed", String(state.authorsSeed));

    try {
      const data = await api(`/api/authors?${params}`);
      if (seq !== state.authorsReqSeq) return;
      state.authorsTotal = Number(data.total || 0);
      state.authorsStarredTotal = Number(data.starred_total || 0);
      const list = data.authors || [];
      const grid = $("authors-grid");

      if (mode === "replace" && (!data.available || !list.length)) {
        grid.innerHTML = `<div class="panel muted">${state.authorsStarredOnly ? "还没有星标作者。点击作者卡片右上角的 ☆ 即可收藏。" : "暂无可浏览的归档作者。"}</div>`;
        state.authorsHasMore = false;
        return;
      }

      const html = list
        .map((a, idx) => renderAuthorCardHtml(a, mode === "replace" && idx < 8))
        .join("");
      if (mode === "replace") {
        grid.innerHTML = html;
        state.authorsStartPage = pageIndex;
        state.authorsEndPage = pageIndex;
      } else if (mode === "append") {
        grid.insertAdjacentHTML("beforeend", html);
        state.authorsEndPage = Math.max(state.authorsEndPage, pageIndex);
      } else if (mode === "prepend") {
        grid.insertAdjacentHTML("afterbegin", html);
        state.authorsStartPage = Math.min(state.authorsStartPage, pageIndex);
      }
      // First paint only carries the leading cover of each card; the other
      // three arrive as the card approaches the viewport.
      hydrateDeferredCovers(grid);
      hydrateVideoPreviews(grid);

      state.authorsHasMore = (state.authorsEndPage + 1) * AUTHORS_PAGE_SIZE < state.authorsTotal;
    } catch (err) {
      if (seq === state.authorsReqSeq) toast(err.message, true);
    } finally {
      if (seq === state.authorsReqSeq) {
        state.authorsLoading = false;
        updateAuthorsChrome();
      }
    }
  }

  $("authors-grid").addEventListener("click", async (e) => {
    const starBtn = e.target.closest(".author-star-btn");
    if (starBtn) {
      e.stopPropagation();
      const authorId = starBtn.dataset.starId;
      const nextStarred = starBtn.dataset.starred !== "1";
      await toggleAuthorStar(authorId, nextStarred, starBtn);
      return;
    }
    const card = e.target.closest(".author-card");
    if (card) {
      state.authorsScrollY = window.scrollY;
      state.currentAuthorId = card.dataset.authorId;
      state.authorDetailKind = "";
      state.pendingLightboxIndex = null;
      loadAuthorDetailReset(0);
      pushRoute();
    }
  });

  async function toggleAuthorStar(authorId, starred, cardBtn = null) {
    try {
      await api(`/api/authors/${encodeURIComponent(authorId)}/star`, {
        method: "PUT",
        body: JSON.stringify({ starred }),
      });
      state.authorsStarredTotal = Math.max(0, (state.authorsStarredTotal || 0) + (starred ? 1 : -1));
      updateStarredFilterButton();

      const btn = cardBtn || document.querySelector(`.author-star-btn[data-star-id="${CSS.escape(authorId)}"]`);
      if (btn) {
        btn.dataset.starred = starred ? "1" : "0";
        btn.textContent = starred ? "★" : "☆";
        btn.classList.toggle("starred", starred);
        btn.title = starred ? "取消星标" : "星标此作者";
      }
      if (state.currentAuthorId === authorId) {
        state.currentAuthorStarred = starred;
        updateDetailStarButton();
      }
      if (state.authorsStarredOnly && !starred && btn) {
        const card = btn.closest(".author-card");
        if (card) card.remove();
      }
      toast(starred ? "已星标作者" : "已取消星标");
    } catch (err) {
      toast(err.message, true);
    }
  }

  function updateDetailStarButton() {
    const btn = $("btn-star-author");
    btn.textContent = state.currentAuthorStarred ? "★ 已星标" : "☆ 星标作者";
    btn.classList.toggle("btn-starred-active", state.currentAuthorStarred);
  }

  $("btn-star-author").addEventListener("click", async () => {
    if (!state.currentAuthorId) return;
    await toggleAuthorStar(state.currentAuthorId, !state.currentAuthorStarred);
  });

  if ("IntersectionObserver" in window) {
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadNextAuthorsPage();
        }
      },
      { rootMargin: "240px 0px" }
    );
    observer.observe($("authors-sentinel"));
    const detailObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadNextAuthorDetailPage();
        }
      },
      { rootMargin: "240px 0px" }
    );
    detailObserver.observe($("detail-sentinel"));
  }

  function backToAuthorList() {
    state.authorDetailReqSeq += 1;
    state.currentAuthorId = null;
    state.pendingLightboxIndex = null;
    $("authors-list-view").classList.remove("hidden");
    $("author-detail-view").classList.add("hidden");
    if (state.authorsEndPage < 0) {
      loadAuthorsReset(0);
    } else {
      window.scrollTo({ top: state.authorsScrollY || 0 });
    }
  }

  $("btn-back-authors").addEventListener("click", () => {
    if (history.state && history.state.authorId) {
      history.back();
    } else {
      backToAuthorList();
    }
  });

  $("detail-kind-filter").querySelectorAll(".seg").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("detail-kind-filter").querySelectorAll(".seg").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.authorDetailKind = btn.dataset.kind;
      loadAuthorDetailReset(0);
    });
  });

  $("btn-edit-alias").addEventListener("click", async () => {
    if (!state.currentAuthorId) return;
    const current = $("detail-author-title").textContent;
    const alias = prompt("输入自定义作者备注（留空清除备注）：", current);
    if (alias === null) return;
    try {
      await api(`/api/authors/${encodeURIComponent(state.currentAuthorId)}/alias`, {
        method: "PUT",
        body: JSON.stringify({ alias }),
      });
      toast("备注已更新");
      await loadAuthorDetailReset(state.authorDetailStartPage);
    } catch (err) {
      toast(err.message, true);
    }
  });

  function updateAuthorDetailChrome() {
    const total = state.authorDetailTotal || 0;
    const totalPages = Math.max(1, Math.ceil(total / AUTHOR_DETAIL_PAGE_SIZE));
    if (total === 0) {
      $("detail-range-info").textContent = "暂无媒体";
    } else if (state.authorDetailStartPage === state.authorDetailEndPage) {
      $("detail-range-info").textContent = `第 ${state.authorDetailStartPage + 1} / ${totalPages} 页（共 ${total} 项）`;
    } else {
      $("detail-range-info").textContent = `已加载第 ${state.authorDetailStartPage + 1}–${Math.max(state.authorDetailStartPage, state.authorDetailEndPage) + 1} / ${totalPages} 页（共 ${total} 项）`;
    }
    $("detail-jump-input").max = String(totalPages);
    $("detail-prev-wrap").classList.toggle("hidden", state.authorDetailStartPage <= 0);
    $("btn-detail-more").classList.toggle("hidden", !state.authorDetailHasMore || state.authorDetailLoading);
    if (state.authorDetailLoading) {
      $("detail-stream-status").textContent = "正在加载媒体…";
    } else if (!total) {
      $("detail-stream-status").textContent = "";
    } else if (state.authorDetailHasMore) {
      $("detail-stream-status").textContent = "向下滚动自动加载更多…";
    } else {
      $("detail-stream-status").textContent = "已加载至最后一页";
    }
  }

  function mediaTileHtml(m, idx) {
    const badge = `<span class="media-badge">${m.kind === "video" ? "MP4" : "IMG"}</span>`;
    if (!m.rel_path || !m.exists) {
      return `<div class="media-tile" data-idx="${idx}"><div class="media-video-placeholder"><span>文件缺失</span><span class="small muted">${esc(m.filename)}</span></div>${badge}</div>`;
    }
    if (m.kind === "video") {
      return `
        <div class="media-tile media-tile-video" data-idx="${idx}" data-video-src="${esc(m.rel_path)}">
          <div class="media-video-placeholder">
            <span class="small muted">${fmtBytes(m.byte_size)}</span>
          </div>
          <div class="play-circle">▶</div>
          ${badge}
        </div>
      `;
    }
    return `
      <div class="media-tile" data-idx="${idx}">
        <img loading="lazy" decoding="async" src="/media/thumb?path=${encodeURIComponent(m.rel_path)}" alt="${esc(m.filename)}" />
        ${badge}
      </div>
    `;
  }

  function bindMediaTiles(grid) {
    grid.querySelectorAll(".media-tile:not([data-bound])").forEach((tile) => {
      tile.dataset.bound = "1";
      tile.addEventListener("click", () => openLightbox(Number(tile.dataset.idx)));
    });
    hydrateVideoPreviews(grid);
  }

  function renderAuthorDetailMedia() {
    const grid = $("detail-media-grid");
    if (!state.authorDetailMedia.length) {
      grid.innerHTML = `<div class="panel muted">没有可展示的媒体文件。</div>`;
      return;
    }
    grid.innerHTML = state.authorDetailMedia.map((m, idx) => mediaTileHtml(m, idx)).join("");
    bindMediaTiles(grid);
  }

  // Append/prepend only the new tiles. Re-rendering the whole grid on every
  // page turn rebuilt all existing <img> nodes and made scrolling jump.
  function appendAuthorDetailMedia(items, prepend) {
    const grid = $("detail-media-grid");
    if (!items.length) return;
    if (!grid.querySelector(".media-tile")) {
      renderAuthorDetailMedia();
      return;
    }
    const start = prepend ? 0 : state.authorDetailMedia.length - items.length;
    const html = items.map((m, i) => mediaTileHtml(m, start + i)).join("");
    if (prepend) {
      grid.insertAdjacentHTML("afterbegin", html);
      grid.querySelectorAll(".media-tile").forEach((tile, index) => {
        tile.dataset.idx = String(index);
      });
    } else {
      grid.insertAdjacentHTML("beforeend", html);
    }
    bindMediaTiles(grid);
  }

  async function loadAuthorDetailReset(startPage = 0) {
    if (!state.currentAuthorId) return;
    $("authors-list-view").classList.add("hidden");
    $("author-detail-view").classList.remove("hidden");
    state.authorDetailReqSeq += 1;
    state.authorDetailStartPage = Math.max(0, startPage);
    state.authorDetailEndPage = state.authorDetailStartPage - 1;
    state.authorDetailTotal = 0;
    state.authorDetailHasMore = false;
    state.authorDetailMedia = [];
    $("detail-media-grid").innerHTML = "";
    await fetchAuthorDetailPage(state.authorDetailStartPage, "replace");
  }

  async function loadNextAuthorDetailPage() {
    if (
      state.authorDetailLoading ||
      !state.authorDetailHasMore ||
      state.view !== "authors" ||
      !state.currentAuthorId
    ) {
      return;
    }
    await fetchAuthorDetailPage(state.authorDetailEndPage + 1, "append");
  }

  async function loadPrevAuthorDetailPage() {
    if (state.authorDetailLoading || state.authorDetailStartPage <= 0 || !state.currentAuthorId) return;
    await fetchAuthorDetailPage(state.authorDetailStartPage - 1, "prepend");
  }

  async function fetchAuthorDetailPage(pageIndex, mode) {
    const seq = state.authorDetailReqSeq;
    const authorId = state.currentAuthorId;
    state.authorDetailLoading = true;
    updateAuthorDetailChrome();
    const params = new URLSearchParams({
      limit: String(AUTHOR_DETAIL_PAGE_SIZE),
      offset: String(pageIndex * AUTHOR_DETAIL_PAGE_SIZE),
    });
    if (state.authorDetailKind) params.set("kind", state.authorDetailKind);
    try {
      const data = await api(`/api/authors/${encodeURIComponent(authorId)}?${params}`);
      if (seq !== state.authorDetailReqSeq || authorId !== state.currentAuthorId) return;
      const a = data.author;
      state.currentAuthorStarred = Boolean(a.is_starred);
      updateDetailStarButton();
      $("detail-author-title").textContent = a.author_alias || a.author_name || `@${a.author_handle}`;
      $("detail-author-sub").textContent = `@${a.author_handle} · ${a.posts_count} 帖 · ${a.media_count} 媒体`;
      state.authorDetailTotal = Number(data.total || 0);
      const media = data.media || [];
      if (mode === "replace") {
        state.authorDetailMedia = media;
        state.authorDetailStartPage = pageIndex;
        state.authorDetailEndPage = pageIndex;
        state.authorDetailAuthorId = authorId;
        renderAuthorDetailMedia();
        if (state.pendingLightboxIndex != null) {
          const pending = state.pendingLightboxIndex;
          state.pendingLightboxIndex = null;
          if (pending >= 0 && pending < state.authorDetailMedia.length) {
            showLightboxAt(pending);
            syncRoute();
          }
        }
      } else if (mode === "append") {
        state.authorDetailMedia.push(...media);
        state.authorDetailEndPage = Math.max(state.authorDetailEndPage, pageIndex);
        appendAuthorDetailMedia(media, false);
      } else if (mode === "prepend") {
        state.authorDetailMedia.unshift(...media);
        state.authorDetailStartPage = Math.min(state.authorDetailStartPage, pageIndex);
        appendAuthorDetailMedia(media, true);
      }
      state.authorDetailHasMore = (state.authorDetailEndPage + 1) * AUTHOR_DETAIL_PAGE_SIZE < state.authorDetailTotal;
    } catch (err) {
      if (seq === state.authorDetailReqSeq) toast(err.message, true);
    } finally {
      if (seq === state.authorDetailReqSeq) {
        state.authorDetailLoading = false;
        updateAuthorDetailChrome();
      }
    }
  }

  // ---- Lightbox ----
  function showLightboxAt(idx) {
    if (idx < 0 || idx >= state.authorDetailMedia.length) return false;
    state.lightboxIndex = idx;
    const item = state.authorDetailMedia[idx];
    const stage = $("lb-stage");
    const fileUrl = `/media/file?path=${encodeURIComponent(item.rel_path || "")}`;
    if (!item.rel_path || !item.exists) {
      stage.innerHTML = `<div class="muted">本地文件不存在：${esc(item.filename)}</div>`;
    } else if (item.kind === "video") {
      stage.innerHTML = `<video src="${fileUrl}" controls autoplay playsinline></video>`;
    } else {
      stage.innerHTML = `<img src="${fileUrl}" alt="${esc(item.filename)}" />`;
    }
    $("lb-text").textContent = item.text || "(无文字内容)";
    $("lb-sub").textContent = `${item.filename} · ${fmtBytes(item.byte_size)} · 归档于 ${fmtTime(item.downloaded_at)}`;
    $("lb-x-link").href = item.post_url || "#";
    $("lb-raw-link").href = fileUrl;
    $("lightbox").classList.remove("hidden");
    document.body.classList.add("lb-open");
    showLightboxHintOnce();
    return true;
  }

  function openLightbox(idx) {
    if (!showLightboxAt(idx)) return;
    pushRoute();
  }

  function navigateLightbox(delta) {
    const next = state.lightboxIndex + delta;
    if (next < 0 || next >= state.authorDetailMedia.length) return;
    showLightboxAt(next);
    syncRoute();
  }

  function closeLightboxNow() {
    $("lb-stage").innerHTML = "";
    $("lightbox").classList.add("hidden");
    $("lightbox").classList.remove("chrome-hidden");
    document.body.classList.remove("lb-open");
    state.lightboxIndex = -1;
  }

  function closeLightbox() {
    if ($("lightbox").classList.contains("hidden")) return;
    if (history.state && history.state.lightbox != null) {
      history.back();
    } else {
      closeLightboxNow();
    }
  }

  $("lb-close").addEventListener("click", closeLightbox);
  $("lb-prev").addEventListener("click", () => navigateLightbox(-1));
  $("lb-next").addEventListener("click", () => navigateLightbox(1));

  document.addEventListener("keydown", (e) => {
    if ($("lightbox").classList.contains("hidden")) return;
    if (e.key === "Escape") closeLightbox();
    else if (e.key === "ArrowLeft") navigateLightbox(-1);
    else if (e.key === "ArrowRight") navigateLightbox(1);
  });

  // Immersive chrome: tap toggles controls, horizontal swipe flips media,
  // downward swipe closes. Buttons/video keep their native behavior.
  let lbPointerStart = null;
  const lbActivePointers = new Set();
  const lightboxEl = $("lightbox");
  lightboxEl.addEventListener("pointerdown", (e) => {
    lbActivePointers.add(e.pointerId);
    // A second finger means a pinch, which the browser handles. The tap and
    // swipe gestures below must not also fire when the fingers lift.
    if (lbActivePointers.size > 1) {
      lbPointerStart = null;
      return;
    }
    if (e.target.closest("button, a, input, video")) return;
    lbPointerStart = { x: e.clientX, y: e.clientY, t: performance.now() };
  });
  lightboxEl.addEventListener("pointerup", (e) => {
    lbActivePointers.delete(e.pointerId);
    if (!lbPointerStart) return;
    const start = lbPointerStart;
    lbPointerStart = null;
    const dx = e.clientX - start.x;
    const dy = e.clientY - start.y;
    const dt = performance.now() - start.t;
    if (Math.abs(dx) < 12 && Math.abs(dy) < 12 && dt < 400) {
      lightboxEl.classList.toggle("chrome-hidden");
    } else if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.2) {
      navigateLightbox(dx < 0 ? 1 : -1);
    } else if (dy > 100 && Math.abs(dy) > Math.abs(dx) * 1.4) {
      closeLightbox();
    }
  });
  lightboxEl.addEventListener("pointercancel", (e) => {
    lbActivePointers.delete(e.pointerId);
    lbPointerStart = null;
  });

  let lightboxHintShown = false;
  function showLightboxHintOnce() {
    if (lightboxHintShown) return;
    lightboxHintShown = true;
    const hint = $("lb-hint");
    if (!hint) return;
    hint.classList.add("visible");
    setTimeout(() => hint.classList.remove("visible"), 3200);
  }

  // ---- Runs ----
  $("btn-refresh-runs").addEventListener("click", loadRuns);
  async function loadRuns() {
    const data = await api("/api/runs");
    renderRunsFromInsights(data);
  }

  function renderRunsFromInsights(data) {
    if (!data || !data.available) {
      $("runs-stats").innerHTML = "";
      $("runs-list").innerHTML = `<div class="muted">尚无归档运行记录。</div>`;
      return;
    }
    const s = data.summary || {};
    $("runs-stats").innerHTML = `
      <div class="stat-card"><div class="stat-val">${s.runs || 0}</div><div class="stat-label">累计运行次数</div></div>
      <div class="stat-card"><div class="stat-val" style="color:var(--ok)">${data.media_done || 0}</div><div class="stat-label">本地已归档媒体</div></div>
      <div class="stat-card"><div class="stat-val" style="color:var(--blue)">${s.skipped || 0}</div><div class="stat-label">累计去重跳过</div></div>
      <div class="stat-card"><div class="stat-val" style="color:var(--warn)">${data.failed_count || 0} / ${data.gone_count || 0}</div><div class="stat-label">待重试失败 / 永久失效</div></div>
    `;
    const stateLabel = {
      completed: ["完成", "pill-ok"],
      completed_with_errors: ["部分失败", "pill-warn"],
      failed: ["失败", "pill-danger"],
      cancelled: ["已取消", "pill-muted"],
      interrupted: ["已中断", "pill-muted"],
      running: ["运行中", "pill-warn"],
    };
    const runs = data.runs || [];
    $("runs-list").innerHTML = runs.length
      ? runs
          .map((r) => {
            const [lbl, cls] = stateLabel[r.state] || [r.state, "pill-muted"];
            const earlyTag = r.early_stopped ? `<span class="pill pill-ok">早停省流</span>` : "";
            return `
              <div class="run-row">
                <div class="row-main">
                  <div class="row-title">${fmtTime(r.started_at)} · ${r.automatic ? "自动调度" : "手动触发"} ${earlyTag}</div>
                  <div class="row-sub">${esc(r.detail || "无补充说明")}</div>
                </div>
                <span class="pill ${cls}">${lbl}</span>
                <div class="small muted">发现 ${r.posts_found} · 新增 ${r.media_downloaded} · 跳过 ${r.media_skipped} · 失效 ${r.media_gone || 0} · 失败 ${r.media_failed}</div>
              </div>
            `;
          })
          .join("")
      : `<div class="muted">暂无运行记录。</div>`;
  }

  // ---- Maintenance ----
  $("fail-state-filter").querySelectorAll(".seg").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("fail-state-filter").querySelectorAll(".seg").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.failuresState = btn.dataset.state;
      state.failuresPage = 0;
      loadMaintenance();
    });
  });

  $("btn-retry-failed").addEventListener("click", async () => {
    try {
      await api("/api/actions/retry-failed", { method: "POST", body: "{}" });
      toast("已开始直接通过 CDN 重试失败项");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-backup-db").addEventListener("click", async () => {
    try {
      await api("/api/actions/backup", { method: "POST", body: "{}" });
      toast("数据库备份已启动");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-verify-db").addEventListener("click", async () => {
    try {
      await api("/api/actions/verify", { method: "POST", body: "{}" });
      toast("已启动离线 SHA-256 校验");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("header-update-badge").addEventListener("click", () => {
    if (state.currentAuthorId) backToAuthorList();
    switchView("maintenance");
    pushRoute();
    const panel = $("update-panel");
    if (panel) {
      panel.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "nearest" });
    }
  });

  $("btn-check-update").addEventListener("click", async () => {
    const btn = $("btn-check-update");
    btn.disabled = true;
    const prevText = btn.textContent;
    btn.textContent = "检查中…";
    try {
      const data = await api("/api/actions/check-update", { method: "POST", body: "{}" });
      renderUpdateInfo(data, data.current_version);
      if (data.status === "update_available") {
        toast(`发现新版本 v${data.latest_version}`);
      } else if (data.status === "error") {
        toast(data.error || "检查更新失败", true);
      } else {
        toast(`当前 v${data.current_version} 已是最新版本`);
      }
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = prevText;
    }
  });

  async function loadMaintenance() {
    const limit = 30;
    const [fails, backups, status] = await Promise.all([
      api(`/api/failures?state=${state.failuresState}&limit=${limit}&offset=${state.failuresPage * limit}`),
      api("/api/backups"),
      api("/api/status"),
    ]);
    const listEl = $("failures-list");
    if (!fails.available || !fails.failed.length) {
      listEl.innerHTML = `<div class="muted small">当前筛选下没有记录。</div>`;
      $("failures-pager").innerHTML = "";
    } else {
      listEl.innerHTML = fails.failed
        .map((f) => {
          const badge = f.state === "gone" ? `<span class="pill pill-muted">已失效 404</span>` : `<span class="pill pill-warn">尝试 ${f.attempts} 次</span>`;
          return `
            <div class="fail-row" data-url="${esc(f.post_url || "")}" data-err="${esc(f.last_error || "")}">
              <div class="row-main">
                <div class="row-title">@${esc(f.author_handle || "unknown")} · ${esc(f.kind)}</div>
                <div class="row-sub">${esc(f.last_error || "未知错误")}</div>
              </div>
              ${badge}
            </div>
          `;
        })
        .join("");
      listEl.querySelectorAll(".fail-row").forEach((row) => {
        row.addEventListener("click", () => {
          const url = row.dataset.url;
          if (url && confirm(`错误详情：\n${row.dataset.err}\n\n是否在浏览器打开原帖？`)) {
            window.open(url, "_blank", "noopener,noreferrer");
          }
        });
      });
      renderPager($("failures-pager"), state.failuresPage, limit, fails.total, (p) => {
        state.failuresPage = p;
        loadMaintenance();
      });
    }

    const bkEl = $("backups-list");
    const bks = backups.backups || [];
    bkEl.innerHTML = bks.length
      ? bks
          .map(
            (b) => `
            <div class="backup-row">
              <div class="row-main">
                <div class="row-title">${esc(b.name)}</div>
                <div class="row-sub">${fmtBytes(b.size)}</div>
              </div>
              <button class="btn btn-ghost btn-sm" data-restore="${esc(b.name)}">恢复</button>
            </div>
          `
          )
          .join("")
      : `<div class="muted small">还没有数据库备份。</div>`;
    bkEl.querySelectorAll("[data-restore]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.restore;
        if (!confirm(`确定用备份 ${name} 覆盖当前数据库吗？系统会自动保留一份恢复前快照。`)) return;
        try {
          await api("/api/actions/restore", { method: "POST", body: JSON.stringify({ filename: name }) });
          toast("正在恢复数据库备份…");
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    const v = status.insights && status.insights.verification;
    $("verify-summary").textContent = v
      ? `${fmtTime(v.at)} · 已核验 ${v.verified}/${v.indexed} · 缺失 ${v.missing} · 哈希不匹配 ${v.mismatched} · 待处理失败 ${v.failed}`
      : "尚未校验过本地归档。";
  }

  function renderPager(container, page, limit, total, onPage) {
    const pages = Math.max(1, Math.ceil((total || 0) / limit));
    if (pages <= 1) {
      container.innerHTML = "";
      return;
    }
    container.innerHTML = `
      <button class="btn btn-ghost btn-sm" id="pg-prev-${container.id}" ${page <= 0 ? "disabled" : ""}>上一页</button>
      <span class="small muted">第 ${page + 1} / ${pages} 页</span>
      <button class="btn btn-ghost btn-sm" id="pg-next-${container.id}" ${page + 1 >= pages ? "disabled" : ""}>下一页</button>
    `;
    $(`pg-prev-${container.id}`).onclick = () => onPage(page - 1);
    $(`pg-next-${container.id}`).onclick = () => onPage(page + 1);
  }

  checkAuthAndBoot();
})();
