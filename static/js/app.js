/**
 * OmniMail (全邮汇) SPA Controller — Ultra-Smooth Gmail-Style Mail-First Workspace.
 * Features: SWR caching, hover & neighbor prefetching, AbortController cancellation,
 * optimistic in-place DOM updates, infinite scroll pagination, and ResizeObserver iframes.
 */
(() => {
  const PAGE_SIZE = 60;
  const MAX_LIST_CACHE = 32;
  const MAX_MSG_CACHE = 80;

  const State = {
    providers: [],
    categories: [],
    accounts: [],
    rules: [],
    stats: null,
    settings: {},
    user: null,
    allowRegistration: true,
    hasUsers: true,

    viewMode: "list",      // 'list' | 'detail'
    folder: "INBOX",       // INBOX | UNREAD | STARRED | SENT | DRAFTS | TRASH
    accountId: null,       // number | null
    category: null,        // category id | null
    quickFilter: "all",    // all | unread | starred | attachments
    search: "",

    messages: [],
    drafts: [],
    totalMessages: 0,
    loadingMore: false,
    selectedMessageId: null,
    currentMessage: null,

    selectedIds: new Set(),

    wizardRegion: "all",
    wizardProviderId: "qq",
    composeFiles: [],
  };

  const Cache = {
    lists: new Map(),      // key -> { items, total, sig }
    messages: new Map(),   // `${id}:${allowRemote ? 1 : 0}` -> detail obj
    counts: new Map(),     // `${accountId || 'all'}` -> fast counts obj
    inflightMsg: new Set(),
  };

  let listAbortCtrl = null;
  let detailAbortCtrl = null;
  let countsAbortCtrl = null;
  let hoverPrefetchTimer = null;
  let activeIframeObserver = null;

  const $ = (id) => document.getElementById(id);

  const ICONS = {
    sun: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>',
    moon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>',
    star: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>',
    sync: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>',
    edit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09c-.66 0-1.25.4-1.51 1z"/></svg>',
    mailOpen: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.2 8.4c.5.38.8.97.8 1.6v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V10a2 2 0 0 1 .8-1.6l8-6a2 2 0 0 1 2.4 0l8 6Z"/><path d="m22 10-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 10"/></svg>',
    mailUnread: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg>',
    trash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
  };

  // ==================== Cache Helpers ====================
  function lruSet(map, key, val, limit) {
    if (map.has(key)) map.delete(key);
    map.set(key, val);
    while (map.size > limit) {
      const oldest = map.keys().next().value;
      map.delete(oldest);
    }
  }

  function currentListKey() {
    return `${State.folder}|${State.accountId || ""}|${State.category || ""}|${State.quickFilter}|${State.search}`;
  }

  function listFingerprint(items, total) {
    if (!items || !items.length) return `0:${total}`;
    return `${total}:${items.length}:${items.map((m) => `${m.id}_${m.is_read ? 1 : 0}_${m.is_starred ? 1 : 0}_${m.category}`).join(",")}`;
  }

  function invalidateCaches({ keepMessages = false } = {}) {
    Cache.lists.clear();
    Cache.counts.clear();
    if (!keepMessages) Cache.messages.clear();
  }

  function updateCachedMessage(msgId, patch) {
    for (const key of [`${msgId}:0`, `${msgId}:1`]) {
      const cached = Cache.messages.get(key);
      if (cached) Object.assign(cached, patch);
    }
    for (const entry of Cache.lists.values()) {
      const item = entry.items.find((x) => x.id === msgId);
      if (item) {
        Object.assign(item, patch);
        entry.sig = listFingerprint(entry.items, entry.total);
      }
    }
  }

  function prefetchMessage(msgId) {
    if (!msgId) return;
    const key = `${msgId}:0`;
    if (Cache.messages.has(key) || Cache.inflightMsg.has(key)) return;
    Cache.inflightMsg.add(key);
    API.getMessage(msgId, false)
      .then((res) => {
        if (res && res.message) lruSet(Cache.messages, key, res.message, MAX_MSG_CACHE);
      })
      .catch(() => {})
      .finally(() => Cache.inflightMsg.delete(key));
  }

  function prefetchNeighbors(msgId) {
    const idx = State.messages.findIndex((m) => m.id === msgId);
    if (idx < 0) return;
    const schedule = window.requestIdleCallback || ((cb) => setTimeout(cb, 50));
    schedule(() => {
      if (idx + 1 < State.messages.length) prefetchMessage(State.messages[idx + 1].id);
      if (idx - 1 >= 0) prefetchMessage(State.messages[idx - 1].id);
    });
  }

  function getCategoryMeta(catId) {
    return State.categories.find((c) => c.id === catId) || {
      id: "general",
      name: "普通邮件",
      color: "#4B5563",
      bg: "#F3F4F6",
    };
  }

  function getProviderMeta(pid) {
    return State.providers.find((p) => p.id === pid) || State.providers[State.providers.length - 1];
  }

  // ==================== View Mode Switch ====================
  function showListView() {
    if (activeIframeObserver) {
      activeIframeObserver.disconnect();
      activeIframeObserver = null;
    }
    if (detailAbortCtrl) {
      detailAbortCtrl.abort();
      detailAbortCtrl = null;
    }
    State.viewMode = "list";
    State.selectedMessageId = null;
    State.currentMessage = null;
    $("readerView").classList.add("hidden");
    $("listView").classList.remove("hidden");
  }

  function showDetailView() {
    State.viewMode = "detail";
    $("listView").classList.add("hidden");
    const rv = $("readerView");
    rv.classList.remove("hidden");
    rv.classList.remove("view-enter");
    void rv.offsetWidth;
    rv.classList.add("view-enter");
  }

  // ==================== Theme ====================
  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    State.settings.theme = t;
    $("themeToggleBtn").innerHTML = t === "dark" ? ICONS.sun : ICONS.moon;
  }

  async function toggleTheme() {
    const next = State.settings.theme === "dark" ? "light" : "dark";
    applyTheme(next);
    try {
      await API.updateSettings({ theme: next });
    } catch {
      // ignore
    }
  }

  // ==================== Multi-User Auth ====================
  function setAuthTab(mode) {
    const isReg = mode === "register" && State.allowRegistration;
    document.querySelectorAll(".auth-tab[data-auth-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.authTab === (isReg ? "register" : "login"));
    });
    $("authLoginForm").classList.toggle("hidden", isReg);
    $("authRegisterForm").classList.toggle("hidden", !isReg);
    $("authErrorMsg").classList.add("hidden");
    $("regErrorMsg").classList.add("hidden");
    setTimeout(() => (isReg ? $("regUsernameInput") : $("authUsernameInput")).focus(), 40);
  }

  function showAuthOverlay(defaultTab = "login") {
    $("authOverlay").classList.remove("hidden");
    $("authRegisterTabBtn").classList.toggle("hidden", !State.allowRegistration);
    $("firstAdminBanner").classList.toggle("hidden", State.hasUsers);
    $("authPasswordInput").value = "";
    $("regPasswordInput").value = "";
    $("regPasswordConfirm").value = "";
    const targetTab = !State.hasUsers ? "register" : defaultTab;
    setAuthTab(targetTab);
  }

  function hideAuthOverlay() {
    $("authOverlay").classList.add("hidden");
  }

  const BOOT_SNAP_KEY = "omnimail:boot_snap_v1";

  function clearBootSnapshot() {
    try {
      localStorage.removeItem(BOOT_SNAP_KEY);
    } catch {
      // ignore storage quota/privacy mode errors
    }
  }

  function saveBootSnapshot() {
    if (!State.user || State.folder !== "INBOX" || State.accountId || State.category || State.quickFilter !== "all" || State.search) {
      return;
    }
    try {
      const payload = {
        ts: Date.now(),
        user: State.user,
        allowRegistration: State.allowRegistration,
        providers: State.providers,
        categories: State.categories,
        accounts: State.accounts,
        stats: State.stats,
        rules: State.rules,
        settings: State.settings,
        messages: (State.messages || []).slice(0, PAGE_SIZE),
        totalMessages: State.totalMessages || 0,
      };
      localStorage.setItem(BOOT_SNAP_KEY, JSON.stringify(payload));
    } catch {
      // ignore storage errors
    }
  }

  function restoreBootSnapshot() {
    try {
      const raw = localStorage.getItem(BOOT_SNAP_KEY);
      if (!raw) return false;
      const snap = JSON.parse(raw);
      if (!snap || !snap.user || !snap.ts || Date.now() - snap.ts > 7 * 24 * 3600 * 1000) {
        clearBootSnapshot();
        return false;
      }
      State.user = snap.user;
      State.allowRegistration = Boolean(snap.allowRegistration);
      State.hasUsers = true;
      State.providers = snap.providers || [];
      State.categories = snap.categories || [];
      State.accounts = snap.accounts || [];
      State.rules = snap.rules || [];
      State.stats = snap.stats || null;
      State.settings = snap.settings || {};
      State.messages = snap.messages || [];
      State.totalMessages = snap.totalMessages || 0;

      applyTheme(State.settings.theme || "light");
      renderUserProfile();
      populateCategorySelects();
      renderSidebar();
      updateListHeaderTitle();
      updateListCountLabel();
      renderMessageList();
      return true;
    } catch {
      clearBootSnapshot();
      return false;
    }
  }

  function wipeWorkspaceOnLogout() {
    clearBootSnapshot();
    resetSyncLivePolling();
    invalidateCaches({ keepMessages: false });
    State.user = null;
    State.accounts = [];
    State.messages = [];
    State.drafts = [];
    State.rules = [];
    State.stats = null;
    State.accountId = null;
    State.category = null;
    State.folder = "INBOX";
    State.quickFilter = "all";
    State.search = "";
    clearBulkSelection();
    showListView();
    $("messageList").innerHTML = "";
    $("accountNavList").innerHTML = "";
    $("mailboxSwitcherBar").innerHTML = "";
    $("sidebarUserCard").classList.add("hidden");
    $("logoutBtn").classList.add("hidden");
    document.querySelectorAll(".modal:not(.hidden)").forEach((m) => m.classList.add("hidden"));
  }

  function renderUserProfile() {
    const u = State.user;
    if (!u) {
      $("sidebarUserCard").classList.add("hidden");
      $("logoutBtn").classList.add("hidden");
      return;
    }
    $("sidebarUserCard").classList.remove("hidden");
    $("logoutBtn").classList.remove("hidden");
    $("sidebarUserAvatar").textContent = Utils.initials(u.display_name || u.username);
    $("sidebarUserAvatar").style.background = Utils.avatarColor(u.username);
    $("sidebarUserName").textContent = u.display_name || u.username;
    $("sidebarUserHandle").textContent = `@${u.username}`;
    $("sidebarUserRoleBadge").classList.toggle("hidden", u.role !== "admin");
  }

  // ==================== Bootstrap, Fast Counts & Refresh ====================
  async function init() {
    bindEvents();
    window.addEventListener("omnimail:auth-required", () => {
      wipeWorkspaceOnLogout();
      showAuthOverlay("login");
    });
    window.addEventListener("pageshow", (e) => {
      if (e.persisted && State.user) {
        runSyncFlow({ auto: true });
      }
    });

    const hadSnapshot = restoreBootSnapshot();
    if (hadSnapshot) {
      // Instant paint succeeded: verify session & refresh directly via bootstrap+listMessages (saves /api/auth/status RTT)
      try {
        await loadBootstrapAndMessages();
        runSyncFlow({ auto: true });
      } catch (err) {
        // 401 is handled by omnimail:auth-required (which clears snapshot and shows login modal)
        if (State.user) {
          Utils.toast(`刷新数据失败：${err.message}`, "error");
        }
      }
      return;
    }

    try {
      const auth = await API.authStatus();
      State.hasUsers = Boolean(auth.has_users);
      State.allowRegistration = Boolean(auth.allow_registration);
      if (!auth.authenticated) {
        clearBootSnapshot();
        applyTheme("light");
        showAuthOverlay(State.hasUsers ? "login" : "register");
        return;
      }
      State.user = auth.user;
      await loadBootstrapAndMessages();
      runSyncFlow({ auto: true });
    } catch (err) {
      Utils.toast(`初始化失败：${err.message}`, "error");
    }
  }

  async function loadBootstrapAndMessages() {
    const [data, initialMsgs] = await Promise.all([
      API.bootstrap(State.accountId),
      API.listMessages({ folder: State.folder, account_id: State.accountId || "", limit: PAGE_SIZE, offset: 0 }),
    ]);

    State.user = data.user || State.user;
    State.allowRegistration = Boolean(data.allow_registration);
    State.hasUsers = true;
    State.providers = data.providers || [];
    State.categories = data.categories || [];
    State.accounts = data.accounts || [];
    State.rules = data.rules || [];
    State.stats = data.stats || null;
    State.settings = data.settings || {};

    applyTheme(State.settings.theme || "light");
    renderUserProfile();
    populateCategorySelects();
    renderSidebar();

    State.messages = initialMsgs.items || [];
    State.totalMessages = initialMsgs.total || 0;
    const key = currentListKey();
    lruSet(Cache.lists, key, {
      items: State.messages,
      total: State.totalMessages,
      sig: listFingerprint(State.messages, State.totalMessages),
    }, MAX_LIST_CACHE);
    updateListHeaderTitle();
    updateListCountLabel();
    renderMessageList();
    saveBootSnapshot();
  }

  /** Full metadata refresh — only called when accounts/rules/settings change. */
  async function refreshMeta() {
    invalidateCaches({ keepMessages: false });
    const data = await API.bootstrap(State.accountId);
    State.user = data.user || State.user;
    State.allowRegistration = Boolean(data.allow_registration);
    State.accounts = data.accounts || [];
    State.stats = data.stats || null;
    State.rules = data.rules || [];
    State.settings = data.settings || {};
    renderUserProfile();
    renderSidebar();
  }

  /** Ultra-fast (<1ms) badge & counter refresh using /api/counts. */
  async function refreshCounts(useCacheFirst = false) {
    const cacheKey = String(State.accountId || "all");
    if (useCacheFirst && Cache.counts.has(cacheKey)) {
      applyFastCounts(Cache.counts.get(cacheKey));
    }

    if (countsAbortCtrl) countsAbortCtrl.abort();
    countsAbortCtrl = new AbortController();
    const reqAccountId = State.accountId;

    try {
      const counts = await API.getCounts(reqAccountId, countsAbortCtrl.signal);
      if (reqAccountId !== State.accountId) return;
      Cache.counts.set(cacheKey, counts);
      applyFastCounts(counts);
    } catch (err) {
      if (err.name !== "AbortError") {
        // silent fallback
      }
    }
  }

  function applyFastCounts(counts) {
    if (!counts) return;
    State.stats = {
      ...(State.stats || {}),
      account_id: counts.account_id,
      folders: counts.folders,
      categories: counts.categories,
    };
    if (counts.account_counts) {
      State.accounts.forEach((a) => {
        const ac = counts.account_counts[String(a.id)];
        if (ac) {
          a.unread_count = ac.unread_count;
          a.total_count = ac.total_count;
        } else {
          a.unread_count = 0;
          a.total_count = 0;
        }
      });
    }
    renderSidebar();
  }

  function applyOptimisticCountDelta({ unreadDelta = 0, starDelta = 0, accountId = null }) {
    if (State.stats && State.stats.folders) {
      if (unreadDelta) {
        State.stats.folders.UNREAD = Math.max(0, (State.stats.folders.UNREAD || 0) + unreadDelta);
      }
      if (starDelta) {
        State.stats.folders.STARRED = Math.max(0, (State.stats.folders.STARRED || 0) + starDelta);
      }
    }
    if (unreadDelta && accountId) {
      const acc = State.accounts.find((a) => a.id === accountId);
      if (acc) acc.unread_count = Math.max(0, (acc.unread_count || 0) + unreadDelta);
    }
    renderSidebar();
  }

  async function switchAccountScope(accountId) {
    const nextId = accountId ? Number(accountId) : null;
    if (State.accountId === nextId && State.viewMode === "list" && !State.category) return;
    State.accountId = nextId;
    State.category = null;
    clearBulkSelection();
    closeMobileDrawer();
    showListView();

    // Instant UI chrome update + parallel counts & list load with SWR cache!
    renderSidebar();
    await Promise.all([refreshCounts(true), loadCurrentList()]);
  }

  function populateCategorySelects() {
    const opts = State.categories
      .map((c) => `<option value="${Utils.escapeHtml(c.id)}">${Utils.escapeHtml(c.name)}</option>`)
      .join("");
    $("detailCategorySelect").innerHTML = opts;
    $("ruleCategory").innerHTML = opts;
  }

  // ==================== Sidebar, Switcher & Category Tabs ====================
  function renderSidebar() {
    const folders = State.stats?.folders || {};
    const setBadge = (id, val) => {
      const el = $(`badge-${id}`);
      if (!el) return;
      el.textContent = val > 0 ? String(val) : "";
      el.classList.toggle("zero", !val);
    };
    setBadge("INBOX", folders.UNREAD || 0);
    setBadge("UNREAD", folders.UNREAD || 0);
    setBadge("STARRED", folders.STARRED || 0);
    setBadge("SENT", folders.SENT || 0);
    setBadge("DRAFTS", folders.DRAFTS || 0);
    setBadge("TRASH", folders.TRASH || 0);

    const activeAcc = State.accountId ? State.accounts.find((a) => a.id === State.accountId) : null;
    $("folderSectionTitle").textContent = activeAcc ? `当前邮箱 · ${activeAcc.provider_short}` : "全部邮箱";
    $("inboxNavLabel").textContent = "收件箱";
    $("exitSingleAccountSidebarBtn").classList.toggle("hidden", !activeAcc);
    $("exitSingleAccountBtn").classList.toggle("hidden", !activeAcc);
    if (!isSyncFlowRunning) {
      $("syncBtnLabel").textContent = activeAcc ? "同步此邮箱" : "同步邮件";
    }

    document.querySelectorAll(".nav-item[data-folder]").forEach((btn) => {
      const isMatch = btn.dataset.folder === State.folder && !State.category;
      btn.classList.toggle("active", isMatch);
    });

    renderMailboxSwitcher(activeAcc);

    const singleBanner = $("singleAccountBanner");
    if (activeAcc) {
      singleBanner.classList.remove("hidden");
      singleBanner.style.borderLeftColor = activeAcc.color;
      $("singleAccountChip").textContent = activeAcc.provider_short;
      $("singleAccountChip").style.background = activeAcc.color;
      $("singleAccountTitle").textContent = `正在单独查看：${activeAcc.display_name}`;
      $("singleAccountEmail").textContent = `(${activeAcc.email})`;
    } else {
      singleBanner.classList.add("hidden");
    }

    const catList = State.stats?.categories || State.categories;
    $("categoryNavList").innerHTML = catList
      .filter((c) => c.id !== "general")
      .map((c) => {
        const active = State.category === c.id ? "active" : "";
        const count = c.total || 0;
        return `
          <button class="nav-item ${active}" data-category="${Utils.escapeHtml(c.id)}">
            <span class="cat-dot" style="background:${Utils.escapeHtml(c.color)}"></span>
            <span class="nav-label">${Utils.escapeHtml(c.name)}</span>
            <span class="nav-badge ${count ? "" : "zero"}">${count || ""}</span>
          </button>`;
      })
      .join("");

    renderCategoryTabs(catList, folders.INBOX || 0);

    const hasDemo = State.accounts.some((a) => a.is_demo);
    const hasReal = State.accounts.some((a) => !a.is_demo);
    $("demoBanner").classList.toggle("hidden", !(hasDemo && !hasReal && !activeAcc));

    if (!State.accounts.length) {
      $("accountNavList").innerHTML = `
        <div class="muted" style="font-size:12px;padding:8px 10px;">
          尚未接入邮箱，点击上方「+ 添加邮箱」开始整合。
        </div>`;
      return;
    }

    $("accountNavList").innerHTML = State.accounts
      .map((a) => {
        const active = State.accountId === a.id ? "active" : "";
        const unread = a.unread_count || 0;
        const errDot = a.sync_status === "error"
          ? `<span class="sync-err-dot" title="${Utils.escapeHtml(a.sync_error || "同步出错")}"></span>`
          : "";
        return `
          <div class="account-item ${active}" data-account-id="${a.id}" title="点击单独查看 ${Utils.escapeHtml(a.email)} 中的邮件">
            <div class="provider-chip" style="background:${Utils.escapeHtml(a.color)}">${Utils.escapeHtml(a.provider_short)}</div>
            <div class="account-meta">
              <div class="account-name-row">
                <span class="account-name">${Utils.escapeHtml(a.display_name)}</span>
                ${active ? '<span class="viewing-tag">查看中</span>' : (a.is_demo ? '<span class="demo-mini-tag">演示</span>' : "")}
                ${errDot}
              </div>
              <div class="account-email">${Utils.escapeHtml(a.email)}</div>
            </div>
            ${unread > 0 ? `<span class="nav-badge account-unread-pill">${unread}</span>` : ""}
            <div class="account-hover-actions">
              <button class="icon-btn xs" data-sync-acc="${a.id}" title="同步此邮箱">${ICONS.sync}</button>
              <button class="icon-btn xs" data-edit-acc="${a.id}" title="编辑邮箱设置">${ICONS.edit}</button>
            </div>
          </div>`;
      })
      .join("");
  }

  function renderMailboxSwitcher(activeAcc) {
    const bar = $("mailboxSwitcherBar");
    if (!bar) return;
    if (!State.accounts.length) {
      bar.innerHTML = "";
      return;
    }
    const totalUnread = State.accounts.reduce((sum, a) => sum + (a.unread_count || 0), 0);
    const allPill = `
      <button type="button" class="mailbox-tab ${!activeAcc ? "active" : ""}" data-switch-acc="all" title="查看全部已整合邮箱">
        <span>全部邮箱</span>
        ${totalUnread > 0 ? `<span class="mailbox-tab-badge">${totalUnread}</span>` : ""}
      </button>`;

    const providerCounts = {};
    State.accounts.forEach((a) => {
      providerCounts[a.provider_id] = (providerCounts[a.provider_id] || 0) + 1;
    });

    const accPills = State.accounts
      .map((a) => {
        const isActive = activeAcc && activeAcc.id === a.id;
        const dup = providerCounts[a.provider_id] > 1;
        const shortDisplay = a.display_name.length > 9 ? `${a.display_name.slice(0, 8)}…` : a.display_name;
        const label = dup ? `${a.provider_short}·${shortDisplay}` : `${a.provider_short} ${shortDisplay}`;
        return `
          <button type="button" class="mailbox-tab ${isActive ? "active" : ""}" data-switch-acc="${a.id}" title="单独查看 ${Utils.escapeHtml(a.display_name)} (${Utils.escapeHtml(a.email)})">
            <span class="mailbox-tab-dot" style="background:${Utils.escapeHtml(a.color)}"></span>
            <span>${Utils.escapeHtml(label)}</span>
            ${a.unread_count > 0 ? `<span class="mailbox-tab-badge">${a.unread_count}</span>` : ""}
          </button>`;
      })
      .join("");

    bar.innerHTML = allPill + accPills;
  }

  function renderCategoryTabs(catList, inboxTotal) {
    const bar = $("categoryTabsBar");
    if (!bar) return;
    const showTabs = State.folder === "INBOX";
    bar.classList.toggle("hidden", !showTabs);
    if (!showTabs) return;

    const allTab = `
      <button type="button" class="cat-tab ${!State.category ? "active" : ""}" data-cat-tab="all" style="--tab-color: var(--accent)">
        <span>主要 / 全部</span>
        ${inboxTotal > 0 ? `<span class="cat-tab-count">${inboxTotal}</span>` : ""}
      </button>`;

    const otherTabs = catList
      .filter((c) => c.id !== "general")
      .map((c) => {
        const active = State.category === c.id ? "active" : "";
        return `
          <button type="button" class="cat-tab ${active}" data-cat-tab="${Utils.escapeHtml(c.id)}" style="--tab-color:${Utils.escapeHtml(c.color)}">
            <span class="cat-dot" style="background:${Utils.escapeHtml(c.color)}"></span>
            <span>${Utils.escapeHtml(c.name)}</span>
            ${c.total > 0 ? `<span class="cat-tab-count">${c.total}</span>` : ""}
          </button>`;
      })
      .join("");

    bar.innerHTML = allTab + otherTabs;
  }

  // ==================== Mail List / Drafts Loading (SWR + Pagination) ====================
  function updateListHeaderTitle() {
    const folderNames = {
      INBOX: "收件箱",
      UNREAD: "未读邮件",
      STARRED: "已加星标",
      SENT: "已发送",
      DRAFTS: "草稿箱",
      TRASH: "回收站",
    };

    const acc = State.accountId ? State.accounts.find((a) => a.id === State.accountId) : null;
    let title = folderNames[State.folder] || "收件箱";
    if (acc) title = `${acc.display_name} · ${title}`;
    if (State.category) {
      const cat = getCategoryMeta(State.category);
      title = acc ? `${acc.display_name} · ${cat.name}` : cat.name;
    }

    $("listTitle").textContent = title;
    $("searchInput").placeholder = acc
      ? `在「${acc.display_name}」中搜索发件人、主题、正文或验证码... (/)`
      : "在全部邮箱中搜索发件人、主题、正文或验证码... (/)";

    const isScoped = Boolean(State.category || State.quickFilter !== "all" || State.search);
    $("clearActiveScopeBtn").classList.toggle("hidden", !isScoped);
    $("filterBar").classList.toggle("hidden", State.folder === "DRAFTS");
  }

  function updateListCountLabel() {
    $("listSubtitle").textContent = State.totalMessages
      ? `显示 1–${State.messages.length} 封，共 ${State.totalMessages} 封`
      : "共 0 封邮件";
  }

  async function loadCurrentList() {
    updateListHeaderTitle();

    if (listAbortCtrl) listAbortCtrl.abort();
    listAbortCtrl = new AbortController();
    const signal = listAbortCtrl.signal;

    if (State.folder === "DRAFTS") {
      try {
        const res = await API.listDrafts(State.accountId, signal);
        State.drafts = res.drafts || [];
        $("listSubtitle").textContent = `共 ${State.drafts.length} 份草稿`;
        renderDraftsList();
      } catch (err) {
        if (err.name !== "AbortError") Utils.toast(err.message, "error");
      }
      return;
    }

    const key = currentListKey();
    const cached = Cache.lists.get(key);
    let renderedSig = "";

    // Stale-While-Revalidate: render cached list in 0ms!
    if (cached) {
      State.messages = cached.items;
      State.totalMessages = cached.total;
      renderedSig = cached.sig;
      updateListCountLabel();
      renderMessageList();
    }

    const params = {
      folder: State.folder,
      account_id: State.accountId || "",
      category: State.category || "",
      unread: State.quickFilter === "unread",
      starred: State.quickFilter === "starred",
      has_attachments: State.quickFilter === "attachments",
      q: State.search,
      limit: PAGE_SIZE,
      offset: 0,
    };

    try {
      const res = await API.listMessages(params, signal);
      if (key !== currentListKey()) return;
      const items = res.items || [];
      const total = res.total || 0;
      const newSig = listFingerprint(items, total);

      lruSet(Cache.lists, key, { items, total, sig: newSig }, MAX_LIST_CACHE);
      State.messages = items;
      State.totalMessages = total;
      updateListCountLabel();

      // Avoid redundant DOM rebuild if nothing actually changed!
      if (newSig !== renderedSig) {
        renderMessageList();
      }
    } catch (err) {
      if (err.name !== "AbortError") Utils.toast(`加载列表失败：${err.message}`, "error");
    }
  }

  async function loadMoreMessages() {
    if (State.loadingMore || State.folder === "DRAFTS") return;
    if (State.messages.length >= State.totalMessages) return;
    State.loadingMore = true;
    const key = currentListKey();

    try {
      const res = await API.listMessages({
        folder: State.folder,
        account_id: State.accountId || "",
        category: State.category || "",
        unread: State.quickFilter === "unread",
        starred: State.quickFilter === "starred",
        has_attachments: State.quickFilter === "attachments",
        q: State.search,
        limit: PAGE_SIZE,
        offset: State.messages.length,
      });
      if (key !== currentListKey()) return;
      const more = res.items || [];
      if (!more.length) return;

      const existingIds = new Set(State.messages.map((m) => m.id));
      const uniqueMore = more.filter((m) => !existingIds.has(m.id));
      if (!uniqueMore.length) return;

      State.messages = State.messages.concat(uniqueMore);
      State.totalMessages = res.total || State.messages.length;
      lruSet(Cache.lists, key, {
        items: State.messages,
        total: State.totalMessages,
        sig: listFingerprint(State.messages, State.totalMessages),
      }, MAX_LIST_CACHE);

      // Append only the new rows cleanly (zero rebuild of existing rows!)
      const el = $("messageList");
      const footer = el.querySelector(".load-more-footer");
      const html = uniqueMore.map(buildMailRowHtml).join("");
      if (footer) {
        footer.insertAdjacentHTML("beforebegin", html);
        if (State.messages.length >= State.totalMessages) footer.remove();
        else footer.textContent = `已加载 ${State.messages.length} / ${State.totalMessages} 封 · 继续下滑加载更多`;
      } else {
        el.insertAdjacentHTML("beforeend", html);
      }
      updateListCountLabel();
    } catch {
      // ignore
    } finally {
      State.loadingMore = false;
    }
  }

  function renderDraftsList() {
    const el = $("messageList");
    if (!State.drafts.length) {
      el.innerHTML = `<div class="list-empty-state">草稿箱为空</div>`;
      return;
    }
    el.innerHTML = State.drafts
      .map((d) => `
        <div class="mail-row unread" data-draft-id="${d.id}">
          <span class="provider-pill-xs" style="background:${Utils.escapeHtml(d.account_color || "#d93025")}">草稿</span>
          <span class="row-sender">${Utils.escapeHtml(d.to_addr || "(未填写收件人)")}</span>
          <div class="row-content">
            <div class="row-subject-snippet">
              <span class="row-subject">${Utils.escapeHtml(d.subject || "(无主题)")}</span>
              <span class="row-snippet"> — ${Utils.escapeHtml(d.body_text || "（空白草稿）")}</span>
            </div>
          </div>
          <div class="row-right">
            <span class="row-time">${Utils.formatRelativeTime(d.updated_at)}</span>
            <div class="row-hover-actions">
              <button class="icon-btn xs danger" data-delete-draft="${d.id}" title="删除草稿">${ICONS.trash}</button>
            </div>
          </div>
        </div>`)
      .join("");
  }

  function buildMailRowHtml(m) {
    const unread = !m.is_read ? "unread" : "";
    const selected = State.selectedIds.has(m.id) ? "selected" : "";
    const checked = State.selectedIds.has(m.id) ? "checked" : "";
    const cat = getCategoryMeta(m.category);
    const showProvider = !State.accountId;

    return `
      <div class="mail-row ${unread} ${selected}" data-msg-id="${m.id}">
        <input type="checkbox" class="row-cb mail-bulk-cb" data-id="${m.id}" ${checked} aria-label="选择邮件" />
        <button class="mail-star-btn ${m.is_starred ? "starred" : ""}" data-toggle-star="${m.id}" title="加星标">
          ${ICONS.star}
        </button>
        ${showProvider ? `<span class="provider-pill-xs" style="background:${Utils.escapeHtml(m.account_color)}" title="${Utils.escapeHtml(m.account_email)}">${Utils.escapeHtml(m.provider_short)}</span>` : ""}
        <span class="row-sender" title="${Utils.escapeHtml(m.sender_name || m.sender_email)}">${Utils.escapeHtml(m.sender_name || m.sender_email)}</span>
        <div class="row-content">
          ${m.otp_code ? `<button class="otp-mini-btn" data-copy-otp="${Utils.escapeHtml(m.otp_code)}" title="点击一键复制验证码">验证码 ${Utils.escapeHtml(m.otp_code)} · 复制</button>` : ""}
          ${!State.category && m.category && m.category !== "general" ? `<span class="cat-pill" style="color:${Utils.escapeHtml(cat.color)};background:${Utils.escapeHtml(cat.bg)}">${Utils.escapeHtml(cat.name)}</span>` : ""}
          <div class="row-subject-snippet">
            <span class="row-subject">${Utils.escapeHtml(m.subject)}</span>
            ${m.snippet ? `<span class="row-snippet"> — ${Utils.escapeHtml(m.snippet)}</span>` : ""}
          </div>
        </div>
        ${m.has_attachments ? '<span class="row-att" title="包含附件">📎</span>' : ""}
        <div class="row-right">
          <span class="row-time">${Utils.formatRelativeTime(m.date_iso)}</span>
          <div class="row-hover-actions">
            <button class="icon-btn xs" data-row-toggle-read="${m.id}" title="${m.is_read ? "标为未读" : "标为已读"}">
              ${m.is_read ? ICONS.mailUnread : ICONS.mailOpen}
            </button>
            <button class="icon-btn xs danger" data-row-delete="${m.id}" title="${m.folder === "TRASH" ? "彻底删除" : "移入回收站"}">
              ${ICONS.trash}
            </button>
          </div>
        </div>
      </div>`;
  }

  function renderMessageList() {
    const el = $("messageList");
    if (!State.messages.length) {
      el.innerHTML = `
        <div class="list-empty-state">
          <div style="font-size:16px;font-weight:600;margin-bottom:6px;color:var(--text-primary);">暂无符合条件的邮件</div>
          <div style="font-size:13px;">可切换其他分类/邮箱，或点击右上角「同步邮件」拉取最新信件。</div>
        </div>`;
      return;
    }

    const rowsHtml = State.messages.map(buildMailRowHtml).join("");
    const moreHtml = State.messages.length < State.totalMessages
      ? `<div class="load-more-footer">已加载 ${State.messages.length} / ${State.totalMessages} 封 · 下滑自动加载更多</div>`
      : "";
    el.innerHTML = rowsHtml + moreHtml;
  }

  function updateBulkUI() {
    const count = State.selectedIds.size;
    $("bulkBar").classList.toggle("hidden", count === 0);
    $("normalToolbarGroup").classList.toggle("hidden", count > 0);
    $("bulkSelectedCount").textContent = `已选 ${count} 封`;
    $("bulkSelectAll").checked = count > 0 && count === State.messages.length;
    $("bulkSelectAll").indeterminate = count > 0 && count < State.messages.length;
  }

  function clearBulkSelection() {
    State.selectedIds.clear();
    updateBulkUI();
  }

  // ==================== Full-Width Reader View (0ms Cache + Skeleton + Neighbor Prefetch) ====================
  function renderReaderSkeleton(preview) {
    renderReaderHeaderAndMeta({
      ...preview,
      cc: "",
      raw_headers: "",
      attachments: [],
      remote_images_blocked: false,
      safe_html: "",
      body_text: "",
    });
    $("detailBodyWrap").innerHTML = `
      <div class="reader-skeleton">
        <div class="skel-line w-85"></div>
        <div class="skel-line w-95"></div>
        <div class="skel-line w-70"></div>
        <div class="skel-line w-90"></div>
      </div>`;
  }

  async function openMessage(msgId, allowRemoteImages = false) {
    State.selectedMessageId = msgId;
    const cacheKey = `${msgId}:${allowRemoteImages ? 1 : 0}`;
    const cached = Cache.messages.get(cacheKey);
    const listPreview = State.messages.find((m) => m.id === msgId);

    if (detailAbortCtrl) detailAbortCtrl.abort();
    detailAbortCtrl = new AbortController();
    const signal = detailAbortCtrl.signal;

    // Immediate zero-latency transition into Reader View!
    if (cached) {
      State.currentMessage = cached;
      renderReader(cached);
      showDetailView();
    } else if (listPreview) {
      renderReaderSkeleton(listPreview);
      showDetailView();
    }

    // Optimistically mark as read immediately (in-place DOM + badge)
    if (listPreview && !listPreview.is_read) {
      listPreview.is_read = true;
      updateCachedMessage(msgId, { is_read: true });
      const rowEl = document.querySelector(`.mail-row[data-msg-id="${msgId}"]`);
      if (rowEl) {
        rowEl.classList.remove("unread");
        const readBtn = rowEl.querySelector("[data-row-toggle-read]");
        if (readBtn) {
          readBtn.title = "标为未读";
          readBtn.innerHTML = ICONS.mailUnread;
        }
      }
      applyOptimisticCountDelta({ unreadDelta: -1, accountId: listPreview.account_id });
      API.patchMessage(msgId, { is_read: true })
        .then(() => refreshCounts(false))
        .catch(() => {});
    }

    if (cached) {
      prefetchNeighbors(msgId);
      return;
    }

    try {
      const res = await API.getMessage(msgId, allowRemoteImages, signal);
      if (State.selectedMessageId !== msgId) return;
      const msg = res.message;
      msg.is_read = true;
      lruSet(Cache.messages, cacheKey, msg, MAX_MSG_CACHE);
      State.currentMessage = msg;
      renderReader(msg);
      if (State.viewMode !== "detail") showDetailView();
      prefetchNeighbors(msgId);
    } catch (err) {
      if (err.name !== "AbortError") Utils.toast(`加载邮件失败：${err.message}`, "error");
    }
  }

  function renderReaderHeaderAndMeta(msg) {
    const idx = State.messages.findIndex((m) => m.id === msg.id);
    if (idx >= 0) {
      $("readerPositionText").textContent = `第 ${idx + 1} / ${State.messages.length} 封`;
      $("prevMsgBtn").disabled = idx === 0;
      $("nextMsgBtn").disabled = idx >= State.messages.length - 1;
    } else {
      $("readerPositionText").textContent = "";
      $("prevMsgBtn").disabled = true;
      $("nextMsgBtn").disabled = true;
    }

    if (msg.otp_code) {
      $("otpBanner").classList.remove("hidden");
      $("otpCodeValue").textContent = msg.otp_code;
    } else {
      $("otpBanner").classList.add("hidden");
    }

    $("remoteImageBanner").classList.toggle("hidden", !msg.remote_images_blocked);

    $("detailSubject").textContent = msg.subject;
    $("detailCategorySelect").value = msg.category || "general";
    const cat = getCategoryMeta(msg.category);
    const badges = [];
    if (msg.category && msg.category !== "general") {
      badges.push(`<span class="cat-pill" style="color:${Utils.escapeHtml(cat.color)};background:${Utils.escapeHtml(cat.bg)}">${Utils.escapeHtml(cat.name)}</span>`);
    }
    if (msg.matched_rule) {
      badges.push(`<span class="cat-pill" style="color:var(--accent);background:var(--accent-soft)">规则：${Utils.escapeHtml(msg.matched_rule)}</span>`);
    }
    $("detailBadges").innerHTML = badges.join("");

    const av = $("detailAvatar");
    av.textContent = Utils.initials(msg.sender_name || msg.sender_email);
    av.style.background = Utils.avatarColor(msg.sender_email || msg.sender_name);

    $("detailSenderName").textContent = msg.sender_name || msg.sender_email;
    $("detailSenderEmail").textContent = msg.sender_email ? `<${msg.sender_email}>` : "";
    $("detailRecipients").textContent = `收件人：${msg.recipients || msg.account_email}`;
    $("detailCc").textContent = msg.cc ? ` · 抄送：${msg.cc}` : "";
    $("detailDate").textContent = Utils.formatFullDate(msg.date_iso);
    $("detailAccountPill").innerHTML = `
      <span class="cat-dot" style="background:${Utils.escapeHtml(msg.account_color)}"></span>
      <span>${Utils.escapeHtml(msg.provider_name)} · ${Utils.escapeHtml(msg.account_email)}</span>`;

    $("detailRawHeaders").classList.add("hidden");
    $("detailRawHeaders").textContent =
      msg.raw_headers ||
      `From: ${msg.sender_name} <${msg.sender_email}>\nTo: ${msg.recipients}\nDate: ${msg.date_iso}\nSubject: ${msg.subject}`;

    $("detailStarBtn").classList.toggle("active-star", Boolean(msg.is_starred));
    $("detailRestoreBtn").classList.toggle("hidden", msg.folder !== "TRASH");
    $("detailDeleteBtn").title = msg.folder === "TRASH" ? "彻底删除" : "移入回收站";
  }

  function renderReader(msg) {
    renderReaderHeaderAndMeta(msg);

    const attStrip = $("detailAttachments");
    const visibleAtts = (msg.attachments || []).filter((a) => !a.content_id);
    if (visibleAtts.length) {
      attStrip.classList.remove("hidden");
      attStrip.innerHTML = visibleAtts
        .map((a) => {
          const ext = (a.filename.split(".").pop() || "FILE").slice(0, 4).toUpperCase();
          const canPreview =
            a.content_type.startsWith("image/") ||
            a.content_type.startsWith("text/") ||
            a.content_type === "application/pdf";
          return `
            <div class="att-card">
              <div class="att-icon">${Utils.escapeHtml(ext)}</div>
              <div class="att-info">
                <div class="att-name" title="${Utils.escapeHtml(a.filename)}">${Utils.escapeHtml(a.filename)}</div>
                <div class="att-size">${Utils.formatBytes(a.size_bytes)}</div>
              </div>
              <div class="att-actions">
                ${canPreview ? `<button class="btn btn-xs btn-soft" data-preview-att="${a.id}" data-att-name="${Utils.escapeHtml(a.filename)}" data-att-type="${Utils.escapeHtml(a.content_type)}">预览</button>` : ""}
                <a class="btn btn-xs btn-ghost" href="/api/attachments/${a.id}?download=1" download="${Utils.escapeHtml(a.filename)}">下载</a>
              </div>
            </div>`;
        })
        .join("");
    } else {
      attStrip.classList.add("hidden");
      attStrip.innerHTML = "";
    }

    if (activeIframeObserver) {
      activeIframeObserver.disconnect();
      activeIframeObserver = null;
    }

    const bodyWrap = $("detailBodyWrap");
    if (msg.safe_html) {
      const iframe = document.createElement("iframe");
      iframe.className = "email-iframe";
      iframe.setAttribute("sandbox", "allow-same-origin allow-popups allow-popups-to-escape-sandbox");
      iframe.setAttribute("referrerpolicy", "no-referrer");
      const imgPolicy = msg.remote_images_blocked ? "'self' data:" : "'self' data: https: http:";
      const innerCsp = `default-src 'none'; img-src ${imgPolicy}; style-src 'unsafe-inline'; font-src data:;`;
      iframe.srcdoc = `<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${innerCsp}"><style>
  html, body { margin: 0; padding: 14px 16px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; font-size: 14.5px; line-height: 1.7; color: #18181b; background: #ffffff; word-break: break-word; overflow-x: auto; }
  img { max-width: 100%; height: auto; }
  img[data-blocked-src] { display: inline-block; padding: 4px 8px; background: #f3f4f6; color: #6b7280; border: 1px dashed #d1d5db; border-radius: 4px; font-size: 12px; }
  a { color: #1a73e8; }
  table { max-width: 100%; }
  pre, code { white-space: pre-wrap; word-break: break-word; }
</style></head><body>${msg.safe_html}</body></html>`;

      const syncHeight = () => {
        try {
          const doc = iframe.contentDocument;
          if (doc && doc.documentElement) {
            const h = Math.max(260, doc.documentElement.scrollHeight + 18);
            iframe.style.height = `${Math.min(h, 4500)}px`;
          }
        } catch {
          iframe.style.height = "560px";
        }
      };

      iframe.onload = () => {
        syncHeight();
        try {
          const body = iframe.contentDocument?.body;
          if (body && typeof ResizeObserver !== "undefined") {
            activeIframeObserver = new ResizeObserver(() => requestAnimationFrame(syncHeight));
            activeIframeObserver.observe(body);
          }
        } catch {
          // ignore
        }
      };
      bodyWrap.innerHTML = "";
      bodyWrap.appendChild(iframe);
    } else {
      bodyWrap.innerHTML = `<div class="plain-body">${Utils.linkifyText(msg.body_text || "（此邮件无正文内容）")}</div>`;
    }

    const scrollBox = document.querySelector(".reader-scroll");
    if (scrollBox) scrollBox.scrollTop = 0;
  }

  // ==================== Account Wizard Modal ====================
  function openAccountModal(editAccountId = null) {
    $("testConnResult").classList.add("hidden");
    $("accPassword").type = "password";
    $("toggleAccPwdBtn").textContent = "显示";

    if (editAccountId) {
      const acc = State.accounts.find((a) => a.id === editAccountId);
      if (!acc) return;
      $("accountModalTitle").textContent = `编辑邮箱 · ${acc.email}`;
      $("accEditId").value = String(acc.id);
      $("accEmail").value = acc.email;
      $("accEmail").readOnly = true;
      $("accDisplayName").value = acc.display_name;
      $("accPassword").value = "";
      $("accPasswordHint").classList.remove("hidden");
      $("accImapHost").value = acc.imap_host;
      $("accImapPort").value = acc.imap_port;
      $("accImapSec").value = acc.imap_security;
      $("accSmtpHost").value = acc.smtp_host;
      $("accSmtpPort").value = acc.smtp_port;
      $("accSmtpSec").value = acc.smtp_security;
      $("deleteAccountBtn").classList.remove("hidden");
      $("saveAccountBtn").textContent = "保存修改";
      selectWizardProvider(acc.provider_id, false);
    } else {
      $("accountModalTitle").textContent = "添加邮箱账号";
      $("accEditId").value = "";
      $("accEmail").value = "";
      $("accEmail").readOnly = false;
      $("accDisplayName").value = "";
      $("accPassword").value = "";
      $("accPasswordHint").classList.add("hidden");
      $("deleteAccountBtn").classList.add("hidden");
      $("saveAccountBtn").textContent = "保存并立即同步";
      selectWizardProvider("qq", true);
    }

    openModal("accountModal");
    if (!editAccountId) setTimeout(() => $("accEmail").focus(), 60);
  }

  function renderProviderPicker() {
    const filtered = State.providers.filter(
      (p) => State.wizardRegion === "all" || p.region === State.wizardRegion
    );
    $("providerPickerGrid").innerHTML = filtered
      .map((p) => `
        <button type="button" class="provider-card ${p.id === State.wizardProviderId ? "selected" : ""}" data-pick-provider="${p.id}">
          <div class="provider-chip" style="background:${Utils.escapeHtml(p.color)}">${Utils.escapeHtml(p.short_name)}</div>
          <span class="provider-card-name">${Utils.escapeHtml(p.name)}</span>
        </button>`)
      .join("");
  }

  function selectWizardProvider(providerId, overwriteServerFields = true) {
    State.wizardProviderId = providerId;
    const p = getProviderMeta(providerId);
    $("accProviderId").value = p.id;
    $("accPasswordLabel").textContent = p.auth_type || "授权码 / 密码";

    if (overwriteServerFields) {
      $("accImapHost").value = p.imap_host || "";
      $("accImapPort").value = p.imap_port || 993;
      $("accImapSec").value = p.imap_security || "ssl";
      $("accSmtpHost").value = p.smtp_host || "";
      $("accSmtpPort").value = p.smtp_port || 465;
      $("accSmtpSec").value = p.smtp_security || "ssl";
    }
    if (p.id === "custom") {
      $("advancedServerDetails").open = true;
    }

    renderProviderPicker();
    renderWizardGuide(p);
  }

  function renderWizardGuide(p) {
    $("wizardGuideCard").innerHTML = `
      <div class="guide-panel-header">
        <div class="provider-chip" style="background:${Utils.escapeHtml(p.color)}">${Utils.escapeHtml(p.short_name)}</div>
        <div>
          <h4>${Utils.escapeHtml(p.name)} 接入指南</h4>
          <div class="muted" style="font-size:11.5px;">认证方式：${Utils.escapeHtml(p.auth_type)}</div>
        </div>
      </div>
      <table class="guide-meta-table">
        <tr><td>IMAP 收信</td><td>${Utils.escapeHtml(p.imap_host || "手动填写")}:${p.imap_port} (${p.imap_security.toUpperCase()})</td></tr>
        <tr><td>SMTP 发信</td><td>${Utils.escapeHtml(p.smtp_host || "手动填写")}:${p.smtp_port} (${p.smtp_security.toUpperCase()})</td></tr>
      </table>
      <ol class="guide-steps">
        ${(p.guide_steps || []).map((s) => `<li>${Utils.escapeHtml(s)}</li>`).join("")}
      </ol>
      ${p.tips ? `<div class="guide-tip">💡 ${Utils.escapeHtml(p.tips)}</div>` : ""}
      ${p.guide_url ? `<div style="margin-top:12px;"><a class="btn btn-soft btn-xs" href="${Utils.escapeHtml(p.guide_url)}" target="_blank" rel="noopener noreferrer">前往 ${Utils.escapeHtml(p.name)} 网页设置 ↗</a></div>` : ""}`;
  }

  function collectAccountFormData() {
    return {
      provider_id: $("accProviderId").value,
      email: $("accEmail").value.trim(),
      display_name: $("accDisplayName").value.trim(),
      password: $("accPassword").value,
      imap_host: $("accImapHost").value.trim(),
      imap_port: Number($("accImapPort").value || 993),
      imap_security: $("accImapSec").value,
      smtp_host: $("accSmtpHost").value.trim(),
      smtp_port: Number($("accSmtpPort").value || 465),
      smtp_security: $("accSmtpSec").value,
    };
  }

  // ==================== Compose Modal ====================
  function openComposeModal(options = {}) {
    if (!State.accounts.length) {
      Utils.toast("请先添加至少一个邮箱账号后再写邮件", "error");
      openAccountModal();
      return;
    }

    $("composeFrom").innerHTML = State.accounts
      .map((a) => `<option value="${a.id}">${Utils.escapeHtml(a.display_name)} &lt;${Utils.escapeHtml(a.email)}&gt;${a.is_demo ? " [演示]" : ""}</option>`)
      .join("");

    const defaultAccId = options.accountId || State.accountId || State.accounts[0].id;
    $("composeFrom").value = String(defaultAccId);
    $("composeTitle").textContent = options.title || "写新邮件";
    $("composeDraftId").value = options.draftId ? String(options.draftId) : "";
    $("composeInReplyTo").value = options.inReplyTo || "";
    $("composeTo").value = options.to || "";
    $("composeCc").value = options.cc || "";
    $("composeBcc").value = options.bcc || "";
    $("composeSubject").value = options.subject || "";
    $("composeEditor").innerHTML = options.bodyHtml || "";

    const showCcBcc = Boolean(options.cc || options.bcc);
    $("composeCcRow").classList.toggle("hidden", !showCcBcc);
    $("composeBccRow").classList.toggle("hidden", !showCcBcc);

    State.composeFiles = [];
    renderComposeAttachments();
    openModal("composeModal");

    setTimeout(() => {
      if (!options.to) $("composeTo").focus();
      else $("composeEditor").focus();
    }, 60);
  }

  function renderComposeAttachments() {
    const wrap = $("composeAttachments");
    if (!State.composeFiles.length) {
      wrap.classList.add("hidden");
      wrap.innerHTML = "";
      return;
    }
    wrap.classList.remove("hidden");
    wrap.innerHTML = State.composeFiles
      .map((f, idx) => `
        <span class="compose-att-chip">
          📎 ${Utils.escapeHtml(f.filename)} <span class="muted">(${Utils.formatBytes(f.size)})</span>
          <button type="button" data-remove-att="${idx}" title="移除">×</button>
        </span>`)
      .join("");
  }

  function openReply(mode) {
    const msg = State.currentMessage;
    if (!msg) return;
    const prefix = mode === "forward" ? "Fwd: " : "Re: ";
    const cleanSubj = msg.subject.replace(/^(Re|Fwd|回复|转发)\s*[:：]\s*/i, "");
    const subject = prefix + cleanSubj;

    let to = "";
    let cc = "";
    if (mode === "reply") {
      to = msg.sender_email;
    } else if (mode === "reply_all") {
      to = msg.sender_email;
      const others = (msg.recipients + "," + msg.cc)
        .split(",")
        .map((s) => s.trim())
        .filter((s) => s && !s.toLowerCase().includes(msg.account_email.toLowerCase()) && !s.toLowerCase().includes(msg.sender_email.toLowerCase()));
      cc = [...new Set(others)].join(", ");
    }

    const quoteHeader = `<br><br><div style="border-left:3px solid #cbd5e1;padding-left:12px;color:#64748b;font-size:13px;">
      <div>---------- 原始邮件 ----------</div>
      <div>发件人：${Utils.escapeHtml(msg.sender_name)} &lt;${Utils.escapeHtml(msg.sender_email)}&gt;</div>
      <div>时间：${Utils.formatFullDate(msg.date_iso)}</div>
      <div>主题：${Utils.escapeHtml(msg.subject)}</div><br>
      <div>${Utils.escapeHtml(msg.body_text || "").replace(/\n/g, "<br>")}</div>
    </div>`;

    openComposeModal({
      title: mode === "forward" ? "转发邮件" : mode === "reply_all" ? "回复全部" : "回复邮件",
      accountId: msg.account_id,
      to,
      cc,
      subject,
      bodyHtml: quoteHeader,
      inReplyTo: mode === "forward" ? "" : msg.message_id,
    });
  }

  // ==================== Guides, Rules, Stats, Settings Modals ====================
  function openGuidesHub() {
    $("guidesModalBody").innerHTML = State.providers
      .map((p) => `
        <div class="guide-card-item">
          <div class="guide-panel-header">
            <div class="provider-chip" style="background:${Utils.escapeHtml(p.color)}">${Utils.escapeHtml(p.short_name)}</div>
            <div style="flex:1">
              <h4>${Utils.escapeHtml(p.name)}</h4>
              <div class="muted" style="font-size:11.5px;">${Utils.escapeHtml(p.auth_type)}</div>
            </div>
            <button class="btn btn-xs btn-soft" data-quick-add-provider="${p.id}">接入此邮箱</button>
          </div>
          <table class="guide-meta-table">
            <tr><td>IMAP</td><td>${Utils.escapeHtml(p.imap_host || "自定义")}:${p.imap_port} (${p.imap_security.toUpperCase()})</td></tr>
            <tr><td>SMTP</td><td>${Utils.escapeHtml(p.smtp_host || "自定义")}:${p.smtp_port} (${p.smtp_security.toUpperCase()})</td></tr>
          </table>
          <ol class="guide-steps">
            ${(p.guide_steps || []).map((s) => `<li>${Utils.escapeHtml(s)}</li>`).join("")}
          </ol>
          ${p.tips ? `<div class="guide-tip">💡 ${Utils.escapeHtml(p.tips)}</div>` : ""}
        </div>`)
      .join("");
    openModal("guidesModal");
  }

  function renderRulesList() {
    const el = $("rulesList");
    if (!State.rules.length) {
      el.innerHTML = `<div class="muted" style="padding:16px;text-align:center;">暂无自定义规则，系统默认启用内置验证码/账单/安全/工作/订阅智能识别。</div>`;
      return;
    }
    const fieldMap = { any: "任意字段", sender: "发件人", subject: "主题", body: "正文" };
    const opMap = { contains: "包含", equals: "等于", regex: "正则匹配" };

    el.innerHTML = State.rules
      .map((r) => {
        const cat = getCategoryMeta(r.target_category);
        const actions = [];
        if (r.action_star) actions.push("自动标星");
        if (r.action_mark_read) actions.push("自动已读");
        return `
          <div class="rule-row">
            <div class="rule-info">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <strong>${Utils.escapeHtml(r.name)}</strong>
                <span class="cat-pill" style="color:${Utils.escapeHtml(cat.color)};background:${Utils.escapeHtml(cat.bg)}">${Utils.escapeHtml(cat.name)}</span>
                ${actions.map((a) => `<span class="demo-mini-tag">${a}</span>`).join("")}
              </div>
              <div class="rule-desc">当「${fieldMap[r.match_field] || r.match_field}」${opMap[r.match_operator] || r.match_operator} <code>${Utils.escapeHtml(r.match_value)}</code></div>
            </div>
            <label class="switch" title="启用/禁用">
              <input type="checkbox" data-toggle-rule="${r.id}" ${r.enabled ? "checked" : ""} />
              <span class="slider"></span>
            </label>
            <button class="btn btn-xs btn-danger-ghost" data-delete-rule="${r.id}">删除</button>
          </div>`;
      })
      .join("");
  }

  async function openStatsModal() {
    const data = await API.getStats();
    const s = data.stats;
    const accs = data.accounts || [];
    const maxAccTotal = Math.max(1, ...accs.map((a) => a.total_count || 0));
    const maxCatTotal = Math.max(1, ...(s.categories || []).map((c) => c.total || 0));

    $("statsModalBody").innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card"><div class="kpi-label">收件箱总数</div><div class="kpi-val">${s.folders.INBOX}</div></div>
        <div class="kpi-card"><div class="kpi-label">待处理未读</div><div class="kpi-val" style="color:var(--accent)">${s.folders.UNREAD}</div></div>
        <div class="kpi-card"><div class="kpi-label">已整合邮箱</div><div class="kpi-val">${accs.length}</div></div>
        <div class="kpi-card"><div class="kpi-label">本地缓存占用</div><div class="kpi-val" style="font-size:19px">${Utils.formatBytes((s.storage.db_bytes || 0) + (s.storage.attachments_bytes || 0))}</div></div>
      </div>

      <div class="stats-section">
        <h4>各邮箱邮件量与未读分布</h4>
        ${accs.map((a) => {
          const pct = Math.round(((a.total_count || 0) / maxAccTotal) * 100);
          return `
            <div class="bar-row">
              <span class="bar-label">${Utils.escapeHtml(a.display_name)}</span>
              <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${Utils.escapeHtml(a.color)}"></div></div>
              <span class="bar-num">${a.total_count || 0} 封 (${a.unread_count || 0}未读)</span>
            </div>`;
        }).join("") || '<div class="muted">暂无邮箱</div>'}
      </div>

      <div class="stats-section">
        <h4>智能分类占比（收件箱）</h4>
        ${(s.categories || []).map((c) => {
          const pct = Math.round(((c.total || 0) / maxCatTotal) * 100);
          return `
            <div class="bar-row">
              <span class="bar-label">${Utils.escapeHtml(c.name)}</span>
              <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${Utils.escapeHtml(c.color)}"></div></div>
              <span class="bar-num">${c.total || 0} 封</span>
            </div>`;
        }).join("")}
      </div>

      <div class="stats-section">
        <h4>近期同步日志</h4>
        ${(s.recent_sync_logs || []).length ? (s.recent_sync_logs || []).map((l) => `
          <div style="display:flex;justify-content:space-between;gap:12px;padding:6px 0;border-bottom:1px solid var(--border);font-size:12.5px;">
            <span><strong>${Utils.escapeHtml(l.account_email || "系统")}</strong> · ${Utils.escapeHtml(l.message)}</span>
            <span class="muted">${Utils.formatFullDate(l.created_at)}</span>
          </div>`).join("") : '<div class="muted" style="font-size:12.5px;">尚无联网同步日志。</div>'}
      </div>`;
    openModal("statsModal");
  }

  async function loadAdminUsersPanel() {
    const card = $("adminPanelCard");
    if (!State.user || State.user.role !== "admin") {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    try {
      const res = await API.adminListUsers();
      $("adminAllowRegToggle").checked = Boolean(res.allow_registration);
      const users = res.users || [];
      $("adminUsersList").innerHTML = users
        .map((u) => {
          const isAdmin = u.role === "admin";
          const statusTag = u.is_active
            ? '<span class="demo-mini-tag" style="color:var(--success);background:var(--success-soft)">正常</span>'
            : '<span class="demo-mini-tag" style="color:var(--danger);background:var(--danger-soft)">已禁用</span>';
          return `
            <div class="admin-user-row">
              <div>
                <strong>${Utils.escapeHtml(u.display_name)}</strong>
                <span class="muted">(@${Utils.escapeHtml(u.username)})</span>
                ${isAdmin ? '<span class="role-badge">管理员</span>' : ""}
                ${statusTag}
                <span class="muted" style="margin-left:6px;font-size:11.5px;">已接 ${u.account_count || 0} 个邮箱</span>
              </div>
              <div class="admin-user-actions">
                ${!isAdmin ? `
                  <button type="button" class="btn btn-xs btn-ghost" data-admin-toggle-user="${u.id}" data-next-active="${u.is_active ? "0" : "1"}">${u.is_active ? "禁用" : "启用"}</button>
                  <button type="button" class="btn btn-xs btn-danger-ghost" data-admin-del-user="${u.id}" data-username="${Utils.escapeHtml(u.username)}">删除</button>
                ` : '<span class="muted" style="font-size:11.5px;">当前管理员</span>'}
              </div>
            </div>`;
        })
        .join("");
    } catch {
      $("adminUsersList").innerHTML = '<div class="muted">加载用户列表失败</div>';
    }
  }

  async function openSettingsModal() {
    $("settingBlockImages").checked = State.settings.block_remote_images !== "false";
    $("settingSyncLimit").value = State.settings.sync_limit || "40";
    $("newAccessPassword").value = "";
    $("currentAccessPassword").value = "";

    const u = State.user;
    $("authStatusDesc").textContent = u
      ? `当前登录账号：${u.display_name} (@${u.username} · ${u.role === "admin" ? "管理员" : "普通用户"})。您的数据与其他注册用户完全隔离。`
      : "每个注册用户均拥有独立的邮箱与数据空间。";

    openModal("settingsModal");
    loadAdminUsersPanel();

    try {
      const res = await API.securityStatus();
      const sec = res.security;
      const badge = $("securityScoreBadge");
      badge.textContent = `防护就绪 ${sec.score} / ${sec.total}`;
      badge.classList.toggle("warn", sec.score < sec.total);

      $("securityChecksList").innerHTML = (sec.checks || [])
        .map((c) => `
          <div class="sec-check-item">
            <span class="sec-check-icon">${c.ok ? "✅" : "⚠️"}</span>
            <div>
              <div class="sec-check-title">${Utils.escapeHtml(c.title)}</div>
              <div class="sec-check-detail">${Utils.escapeHtml(c.detail)}</div>
            </div>
          </div>`)
        .join("");

      const events = sec.audit_events || [];
      $("securityAuditWrap").classList.toggle("hidden", !events.length);
      $("securityAuditList").innerHTML = events
        .map((ev) => `
          <div class="sec-audit-row ${Utils.escapeHtml(ev.severity)}">
            <span>${Utils.escapeHtml(ev.detail)}</span>
            <span class="muted">${Utils.formatRelativeTime(ev.at)}</span>
          </div>`)
        .join("");
    } catch {
      $("securityScoreBadge").textContent = "加载失败";
    }
  }

  async function openAttachmentPreview(attId, filename, contentType) {
    $("previewFileName").textContent = filename;
    $("previewDownloadLink").href = `/api/attachments/${attId}?download=1`;
    $("previewDownloadLink").download = filename;

    const body = $("previewModalBody");
    const url = `/api/attachments/${attId}`;
    if (contentType.startsWith("image/")) {
      body.innerHTML = `<img src="${url}" alt="${Utils.escapeHtml(filename)}" />`;
    } else if (contentType === "application/pdf") {
      body.innerHTML = `<iframe src="${url}" style="width:100%;height:65vh;border:none;border-radius:8px;"></iframe>`;
    } else {
      body.innerHTML = `<div class="muted">正在加载文本预览...</div>`;
      try {
        const resp = await fetch(url);
        const text = await resp.text();
        body.innerHTML = `<pre>${Utils.escapeHtml(text)}</pre>`;
      } catch {
        body.innerHTML = `<div class="muted">无法预览该文件，请点击右上角「下载附件」。</div>`;
      }
    }
    openModal("previewModal");
  }

  function openModal(id) {
    const m = $(id);
    m.classList.remove("hidden");
  }
  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  // ==================== Event Bindings ====================
  function bindEvents() {
    // Multi-User Auth Tabs, Login, Register & Logout
    $("authModeTabs").addEventListener("click", (e) => {
      const tab = e.target.closest("[data-auth-tab]");
      if (tab) setAuthTab(tab.dataset.authTab);
    });

    $("authLoginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("authErrorMsg").classList.add("hidden");
      try {
        const res = await API.login($("authUsernameInput").value.trim(), $("authPasswordInput").value);
        State.user = res.user;
        invalidateCaches({ keepMessages: false });
        hideAuthOverlay();
        await loadBootstrapAndMessages();
        Utils.toast(`欢迎回来，${res.user.display_name}！`, "success", 2200);
        runSyncFlow({ auto: true });
      } catch (err) {
        $("authErrorMsg").textContent = err.message;
        $("authErrorMsg").classList.remove("hidden");
      }
    });

    $("authRegisterForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("regErrorMsg").classList.add("hidden");
      const pwd = $("regPasswordInput").value.trim();
      const confirmPwd = $("regPasswordConfirm").value.trim();
      if (pwd !== confirmPwd) {
        $("regErrorMsg").textContent = "两次输入的密码不一致，请核对";
        $("regErrorMsg").classList.remove("hidden");
        return;
      }
      try {
        const res = await API.register({
          username: $("regUsernameInput").value.trim(),
          display_name: $("regDisplayNameInput").value.trim(),
          password: pwd,
          load_demo: $("regLoadDemo").checked,
        });
        State.user = res.user;
        State.hasUsers = true;
        invalidateCaches({ keepMessages: false });
        hideAuthOverlay();
        await loadBootstrapAndMessages();
        Utils.toast(res.message || "注册成功", "success", 3200);
      } catch (err) {
        $("regErrorMsg").textContent = err.message;
        $("regErrorMsg").classList.remove("hidden");
      }
    });

    $("logoutBtn").addEventListener("click", async () => {
      try {
        await API.logout();
      } catch {
        // ignore
      }
      wipeWorkspaceOnLogout();
      const auth = await API.authStatus().catch(() => ({ has_users: true, allow_registration: State.allowRegistration }));
      State.hasUsers = Boolean(auth.has_users);
      State.allowRegistration = Boolean(auth.allow_registration);
      showAuthOverlay("login");
      Utils.toast("已安全退出当前账号", "info", 2000);
    });
    $("copyDeployCmdBtn").addEventListener("click", () => {
      Utils.copyText($("deployCmdText").textContent.trim(), "部署命令已复制");
    });

    // Home & Theme
    $("brandHomeBtn").addEventListener("click", async () => {
      State.folder = "INBOX";
      State.category = null;
      State.quickFilter = "all";
      State.search = "";
      $("searchInput").value = "";
      $("clearSearchBtn").classList.add("hidden");
      document.querySelectorAll("#filterBar .chip[data-filter]").forEach((c) => c.classList.toggle("active", c.dataset.filter === "all"));
      await switchAccountScope(null);
    });
    $("themeToggleBtn").addEventListener("click", toggleTheme);

    // Mobile drawer
    $("mobileMenuBtn").addEventListener("click", () => {
      $("sidebar").classList.add("open");
      $("sidebarBackdrop").classList.remove("hidden");
    });
    $("sidebarBackdrop").addEventListener("click", closeMobileDrawer);

    // Quick Mailbox Switcher & Exit Single Mailbox buttons
    $("mailboxSwitcherBar").addEventListener("click", async (e) => {
      const tab = e.target.closest("[data-switch-acc]");
      if (!tab) return;
      const val = tab.dataset.switchAcc;
      await switchAccountScope(val === "all" ? null : Number(val));
    });
    $("exitSingleAccountBtn").addEventListener("click", () => switchAccountScope(null));
    $("exitSingleAccountBannerBtn").addEventListener("click", () => switchAccountScope(null));
    $("exitSingleAccountSidebarBtn").addEventListener("click", () => switchAccountScope(null));

    // Core Folders
    document.querySelectorAll(".nav-item[data-folder]").forEach((btn) => {
      btn.addEventListener("click", () => {
        State.folder = btn.dataset.folder;
        State.category = null;
        clearBulkSelection();
        closeMobileDrawer();
        showListView();
        renderSidebar();
        loadCurrentList();
      });
    });

    // Sidebar Smart Categories
    $("categoryNavList").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-category]");
      if (!btn) return;
      State.folder = "INBOX";
      State.category = State.category === btn.dataset.category ? null : btn.dataset.category;
      clearBulkSelection();
      closeMobileDrawer();
      showListView();
      renderSidebar();
      loadCurrentList();
    });

    // Gmail-Style Horizontal Category Tabs
    $("categoryTabsBar").addEventListener("click", (e) => {
      const tab = e.target.closest("[data-cat-tab]");
      if (!tab) return;
      const val = tab.dataset.catTab;
      State.folder = "INBOX";
      State.category = val === "all" ? null : val;
      clearBulkSelection();
      showListView();
      renderSidebar();
      loadCurrentList();
    });

    // Account Sidebar Clicks
    $("accountNavList").addEventListener("click", async (e) => {
      const syncBtn = e.target.closest("[data-sync-acc]");
      if (syncBtn) {
        e.stopPropagation();
        await triggerSingleSync(Number(syncBtn.dataset.syncAcc));
        return;
      }
      const editBtn = e.target.closest("[data-edit-acc]");
      if (editBtn) {
        e.stopPropagation();
        openAccountModal(Number(editBtn.dataset.editAcc));
        return;
      }
      const row = e.target.closest("[data-account-id]");
      if (!row) return;
      const id = Number(row.dataset.accountId);
      await switchAccountScope(State.accountId === id ? null : id);
    });

    // Search (fast 150ms debounce + AbortController cancellation)
    let searchTimer = null;
    $("searchInput").addEventListener("input", (e) => {
      State.search = e.target.value.trim();
      $("clearSearchBtn").classList.toggle("hidden", !State.search);
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        if (State.viewMode === "detail") showListView();
        loadCurrentList();
      }, 150);
    });
    $("clearSearchBtn").addEventListener("click", () => {
      State.search = "";
      $("searchInput").value = "";
      $("clearSearchBtn").classList.add("hidden");
      loadCurrentList();
    });

    // Quick Filters
    $("filterBar").addEventListener("click", (e) => {
      if (e.target.id === "clearActiveScopeBtn") {
        State.category = null;
        State.quickFilter = "all";
        State.search = "";
        $("searchInput").value = "";
        $("clearSearchBtn").classList.add("hidden");
        document.querySelectorAll("#filterBar .chip[data-filter]").forEach((c) => c.classList.toggle("active", c.dataset.filter === "all"));
        renderSidebar();
        loadCurrentList();
        return;
      }
      const chip = e.target.closest(".chip[data-filter]");
      if (!chip) return;
      State.quickFilter = chip.dataset.filter;
      document.querySelectorAll("#filterBar .chip[data-filter]").forEach((c) => c.classList.toggle("active", c === chip));
      loadCurrentList();
    });

    // Gmail Bulk Select All & Bulk Actions (optimistic!)
    $("bulkSelectAll").addEventListener("change", (e) => {
      const checked = e.target.checked;
      State.selectedIds.clear();
      if (checked) State.messages.forEach((m) => State.selectedIds.add(m.id));
      updateBulkUI();
      document.querySelectorAll(".mail-bulk-cb").forEach((cb) => {
        cb.checked = checked;
        cb.closest(".mail-row")?.classList.toggle("selected", checked);
      });
    });

    $("bulkBar").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-bulk]");
      if (!btn) return;
      const ids = [...State.selectedIds];
      if (!ids.length) return;
      const action = btn.dataset.bulk === "trash" && State.folder === "TRASH" ? "delete_forever" : btn.dataset.bulk;
      invalidateCaches({ keepMessages: true });
      await API.bulkMessages(ids, action);
      Utils.toast(`已批量处理 ${ids.length} 封邮件`, "success");
      clearBulkSelection();
      await Promise.all([refreshCounts(false), loadCurrentList()]);
    });

    // Sync Button (Per-account parallel sync + live progressive streaming)
    $("syncAllBtn").addEventListener("click", () => {
      runSyncFlow({ auto: false, singleAccountId: State.accountId || null });
    });

    // Hover Prefetching & Infinite Scroll on Mail List
    const msgListEl = $("messageList");
    msgListEl.addEventListener("pointerover", (e) => {
      const row = e.target.closest(".mail-row[data-msg-id]");
      if (!row) return;
      const msgId = Number(row.dataset.msgId);
      clearTimeout(hoverPrefetchTimer);
      hoverPrefetchTimer = setTimeout(() => prefetchMessage(msgId), 80);
    }, { passive: true });

    msgListEl.addEventListener("pointerout", () => {
      clearTimeout(hoverPrefetchTimer);
    }, { passive: true });

    let scrollTicking = false;
    msgListEl.addEventListener("scroll", () => {
      if (scrollTicking) return;
      scrollTicking = true;
      requestAnimationFrame(() => {
        scrollTicking = false;
        if (msgListEl.scrollTop + msgListEl.clientHeight >= msgListEl.scrollHeight - 260) {
          loadMoreMessages();
        }
      });
    }, { passive: true });

    // Gmail Mail Row Interactions (In-Place Optimistic Updates — zero full re-renders!)
    msgListEl.addEventListener("click", async (e) => {
      const otpBtn = e.target.closest("[data-copy-otp]");
      if (otpBtn) {
        e.stopPropagation();
        await Utils.copyText(otpBtn.dataset.copyOtp, `验证码 ${otpBtn.dataset.copyOtp} 已复制`);
        return;
      }

      const cb = e.target.closest(".mail-bulk-cb");
      if (cb) {
        e.stopPropagation();
        const id = Number(cb.dataset.id);
        if (cb.checked) State.selectedIds.add(id);
        else State.selectedIds.delete(id);
        updateBulkUI();
        cb.closest(".mail-row")?.classList.toggle("selected", cb.checked);
        return;
      }

      // Optimistic Star Toggle (in-place DOM update)
      const starBtn = e.target.closest("[data-toggle-star]");
      if (starBtn) {
        e.stopPropagation();
        const id = Number(starBtn.dataset.toggleStar);
        const m = State.messages.find((x) => x.id === id);
        if (!m) return;
        const nextStar = !m.is_starred;
        m.is_starred = nextStar;
        starBtn.classList.toggle("starred", nextStar);
        updateCachedMessage(id, { is_starred: nextStar });
        applyOptimisticCountDelta({ starDelta: nextStar ? 1 : -1 });
        API.patchMessage(id, { is_starred: nextStar })
          .then(() => refreshCounts(false))
          .catch(() => {
            m.is_starred = !nextStar;
            starBtn.classList.toggle("starred", !nextStar);
          });
        return;
      }

      // Optimistic Read/Unread Toggle (in-place DOM update)
      const readBtn = e.target.closest("[data-row-toggle-read]");
      if (readBtn) {
        e.stopPropagation();
        const id = Number(readBtn.dataset.rowToggleRead);
        const m = State.messages.find((x) => x.id === id);
        if (!m) return;
        const nextRead = !m.is_read;
        m.is_read = nextRead;
        const row = readBtn.closest(".mail-row");
        if (row) row.classList.toggle("unread", !nextRead);
        readBtn.title = nextRead ? "标为未读" : "标为已读";
        readBtn.innerHTML = nextRead ? ICONS.mailUnread : ICONS.mailOpen;
        updateCachedMessage(id, { is_read: nextRead });
        applyOptimisticCountDelta({ unreadDelta: nextRead ? -1 : 1, accountId: m.account_id });
        API.patchMessage(id, { is_read: nextRead })
          .then(() => refreshCounts(false))
          .catch(() => {});
        return;
      }

      // Optimistic Row Delete (smooth slide-out immediately!)
      const delBtn = e.target.closest("[data-row-delete]");
      if (delBtn) {
        e.stopPropagation();
        const id = Number(delBtn.dataset.rowDelete);
        const m = State.messages.find((x) => x.id === id);
        const perm = m && m.folder === "TRASH";
        const row = delBtn.closest(".mail-row");
        if (row) {
          row.classList.add("row-removing");
          setTimeout(() => row.remove(), 170);
        }
        State.messages = State.messages.filter((x) => x.id !== id);
        State.totalMessages = Math.max(0, State.totalMessages - 1);
        updateListCountLabel();
        invalidateCaches({ keepMessages: true });
        if (m && !m.is_read && m.folder === "INBOX") {
          applyOptimisticCountDelta({ unreadDelta: -1, accountId: m.account_id });
        }
        Utils.toast(perm ? "邮件已彻底删除" : "邮件已移入回收站", "success", 2000);
        API.deleteMessage(id, perm)
          .then(() => refreshCounts(false))
          .catch((err) => {
            Utils.toast(`删除失败：${err.message}`, "error");
            loadCurrentList();
          });
        return;
      }

      const delDraftBtn = e.target.closest("[data-delete-draft]");
      if (delDraftBtn) {
        e.stopPropagation();
        const did = Number(delDraftBtn.dataset.deleteDraft);
        delDraftBtn.closest(".mail-row")?.remove();
        State.drafts = State.drafts.filter((d) => d.id !== did);
        $("listSubtitle").textContent = `共 ${State.drafts.length} 份草稿`;
        await API.deleteDraft(did);
        Utils.toast("草稿已删除", "success");
        await refreshCounts(false);
        return;
      }

      const draftRow = e.target.closest("[data-draft-id]");
      if (draftRow) {
        const draft = State.drafts.find((d) => d.id === Number(draftRow.dataset.draftId));
        if (draft) {
          openComposeModal({
            title: "继续编辑草稿",
            draftId: draft.id,
            accountId: draft.account_id,
            to: draft.to_addr,
            cc: draft.cc_addr,
            bcc: draft.bcc_addr,
            subject: draft.subject,
            bodyHtml: draft.body_html || Utils.escapeHtml(draft.body_text || "").replace(/\n/g, "<br>"),
          });
        }
        return;
      }

      const row = e.target.closest("[data-msg-id]");
      if (row) {
        await openMessage(Number(row.dataset.msgId));
      }
    });

    // Reader Navigation & Actions
    $("backToListBtn").addEventListener("click", () => {
      showListView();
    });

    $("prevMsgBtn").addEventListener("click", () => {
      const idx = State.messages.findIndex((m) => m.id === State.selectedMessageId);
      if (idx > 0) openMessage(State.messages[idx - 1].id);
    });

    $("nextMsgBtn").addEventListener("click", () => {
      const idx = State.messages.findIndex((m) => m.id === State.selectedMessageId);
      if (idx >= 0 && idx < State.messages.length - 1) openMessage(State.messages[idx + 1].id);
    });

    $("replyBtn").addEventListener("click", () => openReply("reply"));
    $("quickReplyTrigger").addEventListener("click", () => openReply("reply"));
    $("replyAllBtn").addEventListener("click", () => openReply("reply_all"));
    $("forwardBtn").addEventListener("click", () => openReply("forward"));

    $("copyOtpBtn").addEventListener("click", () => {
      if (State.currentMessage?.otp_code) {
        Utils.copyText(State.currentMessage.otp_code, `验证码 ${State.currentMessage.otp_code} 已复制`);
      }
    });

    $("allowRemoteImagesBtn").addEventListener("click", () => {
      if (State.currentMessage) openMessage(State.currentMessage.id, true);
    });

    $("detailStarBtn").addEventListener("click", () => {
      const m = State.currentMessage;
      if (!m) return;
      const next = !m.is_starred;
      m.is_starred = next;
      $("detailStarBtn").classList.toggle("active-star", next);
      updateCachedMessage(m.id, { is_starred: next });
      const rowStar = document.querySelector(`.mail-star-btn[data-toggle-star="${m.id}"]`);
      if (rowStar) rowStar.classList.toggle("starred", next);
      applyOptimisticCountDelta({ starDelta: next ? 1 : -1 });
      API.patchMessage(m.id, { is_starred: next }).then(() => refreshCounts(false)).catch(() => {});
    });

    $("detailUnreadBtn").addEventListener("click", async () => {
      const m = State.currentMessage;
      if (!m) return;
      updateCachedMessage(m.id, { is_read: false });
      const row = document.querySelector(`.mail-row[data-msg-id="${m.id}"]`);
      if (row) row.classList.add("unread");
      applyOptimisticCountDelta({ unreadDelta: 1, accountId: m.account_id });
      showListView();
      Utils.toast("已标记为未读", "info", 1800);
      API.patchMessage(m.id, { is_read: false }).then(() => refreshCounts(false)).catch(() => {});
    });

    $("detailHeadersBtn").addEventListener("click", () => {
      $("detailRawHeaders").classList.toggle("hidden");
    });

    $("detailCategorySelect").addEventListener("change", async (e) => {
      const m = State.currentMessage;
      if (!m) return;
      const newCat = e.target.value;
      updateCachedMessage(m.id, { category: newCat });
      invalidateCaches({ keepMessages: true });
      await API.patchMessage(m.id, { category: newCat });
      Utils.toast("分类标签已更新", "success");
      renderReaderHeaderAndMeta({ ...m, category: newCat });
      await refreshCounts(false);
    });

    $("detailRestoreBtn").addEventListener("click", async () => {
      const m = State.currentMessage;
      if (!m) return;
      invalidateCaches({ keepMessages: false });
      await API.patchMessage(m.id, { folder: "INBOX" });
      Utils.toast("已移回收件箱", "success");
      showListView();
      await Promise.all([refreshCounts(false), loadCurrentList()]);
    });

    $("detailDeleteBtn").addEventListener("click", async () => {
      const m = State.currentMessage;
      if (!m) return;
      const perm = m.folder === "TRASH";
      State.messages = State.messages.filter((x) => x.id !== m.id);
      State.totalMessages = Math.max(0, State.totalMessages - 1);
      invalidateCaches({ keepMessages: false });
      showListView();
      renderMessageList();
      updateListCountLabel();
      Utils.toast(perm ? "邮件已彻底删除" : "邮件已移入回收站", "success", 2000);
      await API.deleteMessage(m.id, perm);
      await refreshCounts(false);
    });

    $("detailAttachments").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-preview-att]");
      if (!btn) return;
      openAttachmentPreview(Number(btn.dataset.previewAtt), btn.dataset.attName, btn.dataset.attType);
    });

    // Global Modal Triggers
    $("composeBtn").addEventListener("click", () => openComposeModal());
    $("addAccountBtn").addEventListener("click", () => openAccountModal());
    $("topAddAccountBtn").addEventListener("click", () => openAccountModal());
    $("demoBannerAddBtn").addEventListener("click", () => openAccountModal());
    $("openGuidesBtn").addEventListener("click", openGuidesHub);
    $("openRulesBtn").addEventListener("click", () => { renderRulesList(); openModal("rulesModal"); });
    $("openRulesMiniBtn").addEventListener("click", () => { renderRulesList(); openModal("rulesModal"); });
    $("openStatsBtn").addEventListener("click", openStatsModal);
    $("openSettingsBtn").addEventListener("click", openSettingsModal);

    $("guidesModalBody").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-quick-add-provider]");
      if (!btn) return;
      closeModal("guidesModal");
      openAccountModal();
      selectWizardProvider(btn.dataset.quickAddProvider, true);
    });

    // Account Wizard Events
    document.querySelectorAll(".provider-tabs .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        State.wizardRegion = chip.dataset.region;
        document.querySelectorAll(".provider-tabs .chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderProviderPicker();
      });
    });

    $("providerPickerGrid").addEventListener("click", (e) => {
      const card = e.target.closest("[data-pick-provider]");
      if (!card) return;
      selectWizardProvider(card.dataset.pickProvider, true);
    });

    let detectTimer = null;
    $("accEmail").addEventListener("input", (e) => {
      if ($("accEditId").value) return;
      const email = e.target.value.trim();
      clearTimeout(detectTimer);
      if (!email.includes("@")) return;
      detectTimer = setTimeout(async () => {
        try {
          const res = await API.detectProvider(email);
          if (res.provider) {
            selectWizardProvider(res.provider.id, false);
            $("accImapHost").value = res.provider.imap_host;
            $("accImapPort").value = res.provider.imap_port;
            $("accImapSec").value = res.provider.imap_security;
            $("accSmtpHost").value = res.provider.smtp_host;
            $("accSmtpPort").value = res.provider.smtp_port;
            $("accSmtpSec").value = res.provider.smtp_security;
          }
        } catch {
          // ignore
        }
      }, 240);
    });

    $("toggleAccPwdBtn").addEventListener("click", () => {
      const inp = $("accPassword");
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      $("toggleAccPwdBtn").textContent = show ? "隐藏" : "显示";
    });

    $("testConnBtn").addEventListener("click", async () => {
      const btn = $("testConnBtn");
      const box = $("testConnResult");
      btn.disabled = true;
      btn.textContent = "正在连接测试...";
      box.className = "test-result";
      box.textContent = "正在验证 IMAP 收信与 SMTP 发信服务器，请稍候...";
      box.classList.remove("hidden");
      try {
        const res = await API.testAccount(collectAccountFormData());
        box.className = `test-result ${res.ok ? "ok" : "err"}`;
        box.innerHTML = `
          <div><strong>${res.imap_ok ? "✅" : "❌"} ${Utils.escapeHtml(res.imap_message || "")}</strong></div>
          <div><strong>${res.smtp_ok ? "✅" : "❌"} ${Utils.escapeHtml(res.smtp_message || "")}</strong></div>`;
      } catch (err) {
        box.className = "test-result err";
        box.textContent = err.message;
      } finally {
        btn.disabled = false;
        btn.textContent = "测试 IMAP / SMTP 连接";
      }
    });

    $("accountForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const editId = $("accEditId").value;
      const data = collectAccountFormData();
      const btn = $("saveAccountBtn");

      if (!editId && !data.password) {
        Utils.toast("请填写授权码或客户端专用密码", "error");
        return;
      }
      btn.disabled = true;
      btn.textContent = editId ? "正在保存..." : "正在保存并同步...";
      try {
        if (editId) {
          await API.updateAccount(Number(editId), data);
          Utils.toast("邮箱设置已更新", "success");
          closeModal("accountModal");
          await refreshMeta();
          await loadCurrentList();
        } else {
          const res = await API.createAccount({ ...data, sync_now: false });
          closeModal("accountModal");
          await refreshMeta();
          await loadCurrentList();
          if (res.account && !res.account.is_demo) {
            Utils.toast("邮箱接入成功！正在后台高速同步最新邮件...", "success", 2800);
            triggerSingleSync(res.account.id, { silentStart: true });
          } else {
            Utils.toast("邮箱接入成功！", "success");
          }
        }
      } catch (err) {
        Utils.toast(err.message, "error", 4500);
      } finally {
        btn.disabled = false;
        btn.textContent = editId ? "保存修改" : "保存并立即同步";
      }
    });

    $("deleteAccountBtn").addEventListener("click", async () => {
      const editId = Number($("accEditId").value);
      if (!editId) return;
      if (!confirm("确定移除该邮箱吗？这只会删除本地缓存，不会删除原邮箱服务器上的邮件。")) return;
      await API.deleteAccount(editId);
      if (State.accountId === editId) State.accountId = null;
      showListView();
      closeModal("accountModal");
      Utils.toast("已移除该邮箱", "success");
      await refreshMeta();
      await loadCurrentList();
    });

    // Compose Events
    $("toggleCcBccBtn").addEventListener("click", () => {
      $("composeCcRow").classList.toggle("hidden");
      $("composeBccRow").classList.toggle("hidden");
    });

    document.querySelectorAll(".editor-toolbar .tool-btn[data-cmd]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("composeEditor").focus();
        document.execCommand(btn.dataset.cmd, false, null);
      });
    });

    $("insertLinkBtn").addEventListener("click", () => {
      const url = prompt("请输入链接地址（如 https://example.com）：", "https://");
      if (url && /^https?:\/\//i.test(url)) {
        $("composeEditor").focus();
        document.execCommand("createLink", false, url);
      }
    });

    $("composeFileInput").addEventListener("change", async (e) => {
      const files = [...(e.target.files || [])];
      for (const f of files) {
        if (f.size > 20 * 1024 * 1024) {
          Utils.toast(`文件 ${f.name} 超过 20MB 限制`, "error");
          continue;
        }
        const b64 = await Utils.fileToBase64(f);
        State.composeFiles.push({
          filename: f.name,
          content_type: f.type || "application/octet-stream",
          size: f.size,
          content_base64: b64,
        });
      }
      e.target.value = "";
      renderComposeAttachments();
    });

    $("composeAttachments").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-remove-att]");
      if (!btn) return;
      State.composeFiles.splice(Number(btn.dataset.removeAtt), 1);
      renderComposeAttachments();
    });

    $("saveDraftBtn").addEventListener("click", async () => {
      const payload = {
        id: $("composeDraftId").value ? Number($("composeDraftId").value) : null,
        account_id: Number($("composeFrom").value),
        to_addr: $("composeTo").value.trim(),
        cc_addr: $("composeCc").value.trim(),
        bcc_addr: $("composeBcc").value.trim(),
        subject: $("composeSubject").value.trim(),
        body_html: $("composeEditor").innerHTML,
        body_text: $("composeEditor").innerText,
      };
      const res = await API.saveDraft(payload);
      $("composeDraftId").value = String(res.draft.id);
      Utils.toast("已保存至草稿箱", "success");
      await refreshCounts(false);
      if (State.folder === "DRAFTS") await loadCurrentList();
    });

    $("discardDraftBtn").addEventListener("click", () => closeModal("composeModal"));

    $("composeForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("sendMailBtn");
      btn.disabled = true;
      btn.textContent = "正在发送...";
      try {
        const res = await API.sendEmail({
          account_id: Number($("composeFrom").value),
          to: $("composeTo").value.trim(),
          cc: $("composeCc").value.trim(),
          bcc: $("composeBcc").value.trim(),
          subject: $("composeSubject").value.trim(),
          body_html: $("composeEditor").innerHTML,
          body_text: $("composeEditor").innerText,
          in_reply_to: $("composeInReplyTo").value,
          draft_id: $("composeDraftId").value ? Number($("composeDraftId").value) : null,
          attachments: State.composeFiles,
        });
        Utils.toast(res.message || "邮件已发送", "success", 3500);
        closeModal("composeModal");
        invalidateCaches({ keepMessages: true });
        await Promise.all([refreshCounts(false), loadCurrentList()]);
      } catch (err) {
        Utils.toast(err.message, "error", 5000);
      } finally {
        btn.disabled = false;
        btn.textContent = "发送邮件";
      }
    });

    // Rules Events
    $("ruleForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await API.createRule({
          name: $("ruleName").value.trim(),
          match_field: $("ruleField").value,
          match_operator: $("ruleOperator").value,
          match_value: $("ruleValue").value.trim(),
          target_category: $("ruleCategory").value,
          action_star: $("ruleAutoStar").checked,
          action_mark_read: $("ruleAutoRead").checked,
          apply_now: true,
        });
        $("ruleForm").reset();
        Utils.toast(`规则已创建，并重新归类 ${res.reclassified || 0} 封邮件`, "success");
        await refreshMeta();
        renderRulesList();
        await loadCurrentList();
      } catch (err) {
        Utils.toast(err.message, "error");
      }
    });

    $("rulesList").addEventListener("change", async (e) => {
      const cb = e.target.closest("[data-toggle-rule]");
      if (!cb) return;
      await API.updateRule(Number(cb.dataset.toggleRule), { enabled: cb.checked, apply_now: true });
      await refreshMeta();
      await loadCurrentList();
    });

    $("rulesList").addEventListener("click", async (e) => {
      const del = e.target.closest("[data-delete-rule]");
      if (!del) return;
      await API.deleteRule(Number(del.dataset.deleteRule));
      Utils.toast("规则已删除", "success");
      await refreshMeta();
      renderRulesList();
    });

    $("reclassifyAllBtn").addEventListener("click", async () => {
      const res = await API.reclassifyAll();
      Utils.toast(res.message, "success");
      invalidateCaches({ keepMessages: false });
      await Promise.all([refreshCounts(false), loadCurrentList()]);
    });

    // Settings Events
    $("settingBlockImages").addEventListener("change", async (e) => {
      await API.updateSettings({ block_remote_images: e.target.checked });
      State.settings.block_remote_images = e.target.checked ? "true" : "false";
      Cache.messages.clear();
      Utils.toast("隐私图片设置已保存", "success");
    });

    $("settingSyncLimit").addEventListener("change", async (e) => {
      await API.updateSettings({ sync_limit: e.target.value });
      State.settings.sync_limit = e.target.value;
      Utils.toast("同步上限设置已保存", "success");
    });

    $("accessPasswordForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const newPwd = $("newAccessPassword").value.trim();
        const curPwd = $("currentAccessPassword").value;
        const res = await API.setAccessPassword(newPwd, curPwd);
        Utils.toast(res.message, "success", 3200);
        $("newAccessPassword").value = "";
        $("currentAccessPassword").value = "";
        openSettingsModal();
      } catch (err) {
        Utils.toast(err.message, "error", 4000);
      }
    });

    $("revokeSessionsBtn").addEventListener("click", async () => {
      try {
        const res = await API.revokeAllSessions();
        Utils.toast(res.message, "success", 3500);
        openSettingsModal();
      } catch (err) {
        Utils.toast(err.message, "error");
      }
    });

    $("adminAllowRegToggle").addEventListener("change", async (e) => {
      try {
        const res = await API.adminUpdateSettings({ allow_registration: e.target.checked });
        State.allowRegistration = Boolean(res.allow_registration);
        Utils.toast(State.allowRegistration ? "已开放新用户自由注册" : "已关闭新用户自由注册", "success");
      } catch (err) {
        e.target.checked = !e.target.checked;
        Utils.toast(err.message, "error");
      }
    });

    $("adminUsersList").addEventListener("click", async (e) => {
      const toggleBtn = e.target.closest("[data-admin-toggle-user]");
      if (toggleBtn) {
        const targetId = Number(toggleBtn.dataset.adminToggleUser);
        const nextActive = toggleBtn.dataset.nextActive === "1";
        try {
          await API.adminSetUserActive(targetId, nextActive);
          Utils.toast(nextActive ? "已重新启用该用户" : "已禁用该用户并强制下线", "success");
          loadAdminUsersPanel();
        } catch (err) {
          Utils.toast(err.message, "error");
        }
        return;
      }
      const delBtn = e.target.closest("[data-admin-del-user]");
      if (delBtn) {
        const targetId = Number(delBtn.dataset.adminDelUser);
        const uname = delBtn.dataset.username;
        if (!confirm(`确定删除用户 @${uname} 及其所有关联邮箱缓存吗？此操作不可恢复。`)) return;
        try {
          await API.adminDeleteUser(targetId);
          Utils.toast(`已删除用户 @${uname}`, "success");
          loadAdminUsersPanel();
        } catch (err) {
          Utils.toast(err.message, "error");
        }
      }
    });

    $("clearDemoBtn").addEventListener("click", async () => {
      if (!confirm("确定清空所有演示邮箱和演示邮件吗？（不会影响您接入的真实邮箱）")) return;
      const res = await API.clearDemo();
      Utils.toast(res.message, "success");
      State.accountId = null;
      showListView();
      closeModal("settingsModal");
      await refreshMeta();
      await loadCurrentList();
    });

    $("resetDemoBtn").addEventListener("click", async () => {
      const res = await API.resetDemo();
      Utils.toast(res.message, "success");
      closeModal("settingsModal");
      await refreshMeta();
      await loadCurrentList();
    });

    // Modal closing
    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll(".modal").forEach((modal) => {
      modal.addEventListener("click", (e) => {
        if (e.target === modal) closeModal(modal.id);
      });
    });

    // Keyboard shortcuts
    document.addEventListener("keydown", (e) => {
      const tag = (e.target.tagName || "").toLowerCase();
      const inEditable = tag === "input" || tag === "textarea" || tag === "select" || e.target.isContentEditable;

      if (e.key === "Escape") {
        const openModals = [...document.querySelectorAll(".modal:not(.hidden)")];
        if (openModals.length) {
          openModals.forEach((m) => m.classList.add("hidden"));
        } else if (State.viewMode === "detail") {
          showListView();
        }
        closeMobileDrawer();
        return;
      }
      if (inEditable) return;

      if (e.key === "/") {
        e.preventDefault();
        $("searchInput").focus();
      } else if (e.key.toLowerCase() === "c") {
        e.preventDefault();
        openComposeModal();
      } else if (e.key.toLowerCase() === "u" && State.viewMode === "detail") {
        e.preventDefault();
        showListView();
      } else if (e.key.toLowerCase() === "r" && State.currentMessage) {
        e.preventDefault();
        openReply("reply");
      } else if (e.key.toLowerCase() === "s" && State.currentMessage) {
        e.preventDefault();
        $("detailStarBtn").click();
      } else if (State.viewMode === "detail" && (e.key.toLowerCase() === "j" || e.key.toLowerCase() === "k")) {
        e.preventDefault();
        const idx = State.messages.findIndex((m) => m.id === State.selectedMessageId);
        if (idx >= 0) {
          const next = idx + (e.key.toLowerCase() === "j" ? 1 : -1);
          if (next >= 0 && next < State.messages.length) openMessage(State.messages[next].id);
        }
      }
    });
  }

  let isSyncFlowRunning = false;
  let activeSyncCount = 0;
  let syncPollTimer = null;
  let syncPollBusy = false;
  let lastSyncCountsSig = "";

  function resetSyncLivePolling() {
    isSyncFlowRunning = false;
    activeSyncCount = 0;
    syncPollBusy = false;
    lastSyncCountsSig = "";
    if (syncPollTimer) {
      clearInterval(syncPollTimer);
      syncPollTimer = null;
    }
  }

  async function runSyncFlow({ auto = false, singleAccountId = null } = {}) {
    if (!State.user || isSyncFlowRunning) return;

    const realAccounts = State.accounts.filter((a) => a.is_enabled && !a.is_demo);
    if (!singleAccountId && !realAccounts.length) {
      if (!auto) Utils.toast("当前暂无需要联网同步的真实邮箱", "info");
      return;
    }

    const btn = $("syncAllBtn");
    const icon = btn?.querySelector(".sync-icon");
    const label = $("syncBtnLabel");
    isSyncFlowRunning = true;
    if (btn) btn.disabled = true;
    if (icon) icon.classList.add("spinning");
    startSyncLivePolling();

    try {
      if (singleAccountId) {
        if (label) label.textContent = "同步中...";
        const res = await API.syncAccount(singleAccountId);
        if (!auto) {
          Utils.toast(res.ok ? (res.message || "该邮箱同步完成") : (res.error || "同步失败"), res.ok ? "success" : "error", 4000);
        }
      } else {
        let completed = 0;
        let totalFetched = 0;
        let failedCount = 0;
        if (label) label.textContent = `同步中 0/${realAccounts.length}`;

        await Promise.all(
          realAccounts.map(async (acc) => {
            try {
              const res = await API.syncAccount(acc.id);
              if (res && res.ok) {
                totalFetched += Number(res.fetched || 0);
              } else {
                failedCount += 1;
              }
            } catch {
              failedCount += 1;
            } finally {
              completed += 1;
              if (label && isSyncFlowRunning) {
                label.textContent = `同步中 ${completed}/${realAccounts.length}`;
              }
              if (State.user) {
                invalidateCaches({ keepMessages: false });
                refreshCounts(false);
                if (State.viewMode === "list") loadCurrentList();
              }
            }
          })
        );

        if (auto) {
          if (totalFetched > 0) {
            Utils.toast(`自动同步完成，新增 ${totalFetched} 封新邮件`, "success", 3000);
          } else if (failedCount > 0) {
            Utils.toast(`自动同步完成，${failedCount} 个邮箱连接异常`, "error", 3200);
          }
        } else {
          Utils.toast(
            failedCount
              ? `同步完成：新增 ${totalFetched} 封，${failedCount} 个账号报错`
              : `全部邮箱同步完成，新增 ${totalFetched} 封邮件`,
            failedCount ? "error" : "success",
            3800
          );
        }
      }

      if (State.user) {
        invalidateCaches({ keepMessages: false });
        await Promise.all([refreshCounts(false), loadCurrentList()]);
      }
    } catch (err) {
      if (!auto) Utils.toast(`同步失败：${err.message}`, "error");
    } finally {
      isSyncFlowRunning = false;
      stopSyncLivePolling();
      if (btn) btn.disabled = false;
      if (icon && activeSyncCount === 0) icon.classList.remove("spinning");
      if (label) label.textContent = State.accountId ? "同步此邮箱" : "同步邮件";
    }
  }

  function buildCountsSigFromStats(folders, accountCounts) {
    return JSON.stringify([folders || null, accountCounts || null]);
  }

  function snapshotCurrentCountsSig() {
    const accMap = {};
    (State.accounts || []).forEach((a) => {
      accMap[String(a.id)] = {
        unread_count: a.unread_count || 0,
        total_count: a.total_count || 0,
      };
    });
    return buildCountsSigFromStats(State.stats?.folders || null, accMap);
  }

  function startSyncLivePolling() {
    activeSyncCount += 1;
    if (syncPollTimer) return;
    lastSyncCountsSig = snapshotCurrentCountsSig();
    syncPollTimer = setInterval(async () => {
      if (!State.user || syncPollBusy || activeSyncCount <= 0) return;
      syncPollBusy = true;
      try {
        const counts = await API.getCounts(State.accountId);
        if (!State.user || !counts) return;
        const sig = buildCountsSigFromStats(counts.folders, counts.account_counts);
        if (sig !== lastSyncCountsSig) {
          lastSyncCountsSig = sig;
          applyFastCounts(counts);
          invalidateCaches({ keepMessages: false });
          if (State.viewMode === "list") {
            await loadCurrentList();
          }
        }
      } catch {
        // silent retry on next tick
      } finally {
        syncPollBusy = false;
      }
    }, 1500);
  }

  function stopSyncLivePolling() {
    activeSyncCount = Math.max(0, activeSyncCount - 1);
    if (activeSyncCount === 0 && syncPollTimer) {
      clearInterval(syncPollTimer);
      syncPollTimer = null;
      syncPollBusy = false;
    }
  }

  async function triggerSingleSync(accountId, opts = {}) {
    if (!opts.silentStart) {
      Utils.toast("正在高速同步该邮箱...", "info", 1600);
    }
    const syncIcon = $("syncAllBtn")?.querySelector(".sync-icon");
    if (syncIcon) syncIcon.classList.add("spinning");
    startSyncLivePolling();
    try {
      const res = await API.syncAccount(accountId);
      Utils.toast(res.ok ? (res.message || "同步完成") : (res.error || "同步失败"), res.ok ? "success" : "error", 4200);
      if (State.user) {
        invalidateCaches({ keepMessages: false });
        await Promise.all([refreshCounts(false), loadCurrentList()]);
      }
    } catch (err) {
      Utils.toast(err.message, "error");
    } finally {
      stopSyncLivePolling();
      if (activeSyncCount === 0 && syncIcon) {
        syncIcon.classList.remove("spinning");
      }
    }
  }

  function closeMobileDrawer() {
    $("sidebar").classList.remove("open");
    $("sidebarBackdrop").classList.add("hidden");
  }

  document.addEventListener("DOMContentLoaded", init);
})();
