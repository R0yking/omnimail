/**
 * Fetch API wrapper for OmniMail backend with AbortSignal support.
 */
const API = {
  async request(url, options = {}) {
    const opts = {
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "OmniMail",
        ...(options.headers || {}),
      },
      ...options,
    };
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
    }

    const res = await fetch(url, opts);
    let data = {};
    try {
      data = await res.json();
    } catch {
      data = { ok: false, error: `HTTP ${res.status}` };
    }

    if (res.status === 401 && data.auth_required) {
      window.dispatchEvent(new CustomEvent("omnimail:auth-required", {
        detail: { setupRequired: Boolean(data.setup_required) },
      }));
      throw new Error(data.error || "需要输入访问密码");
    }
    if (!res.ok && data.ok === false) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  },

  authStatus: () => API.request("/api/auth/status"),
  login: (username, password) =>
    API.request("/api/auth/login", { method: "POST", body: { username, password } }),
  register: (payload) =>
    API.request("/api/auth/register", { method: "POST", body: payload }),
  logout: () => API.request("/api/auth/logout", { method: "POST" }),
  setAccessPassword: (password, currentPassword = "") =>
    API.request("/api/auth/password", { method: "POST", body: { password, current_password: currentPassword } }),
  revokeAllSessions: () => API.request("/api/auth/revoke-all", { method: "POST", body: {} }),
  securityStatus: () => API.request("/api/security/status"),

  adminListUsers: () => API.request("/api/admin/users"),
  adminUpdateSettings: (payload) => API.request("/api/admin/settings", { method: "PUT", body: payload }),
  adminSetUserActive: (userId, isActive) =>
    API.request(`/api/admin/users/${userId}`, { method: "PATCH", body: { is_active: isActive } }),
  adminDeleteUser: (userId) => API.request(`/api/admin/users/${userId}`, { method: "DELETE" }),

  bootstrap: (accountId = null) =>
    API.request(`/api/bootstrap${accountId ? `?account_id=${encodeURIComponent(accountId)}` : ""}`),
  getCounts: (accountId = null, signal = undefined) =>
    API.request(`/api/counts${accountId ? `?account_id=${encodeURIComponent(accountId)}` : ""}`, { signal }),
  detectProvider: (email) => API.request(`/api/providers/detect?email=${encodeURIComponent(email)}`),

  listAccounts: () => API.request("/api/accounts"),
  testAccount: (payload) => API.request("/api/accounts/test", { method: "POST", body: payload }),
  createAccount: (payload) => API.request("/api/accounts", { method: "POST", body: payload }),
  updateAccount: (id, payload) => API.request(`/api/accounts/${id}`, { method: "PUT", body: payload }),
  deleteAccount: (id) => API.request(`/api/accounts/${id}`, { method: "DELETE" }),
  syncAccount: (id) => API.request(`/api/accounts/${id}/sync`, { method: "POST", body: {} }),
  syncAll: () => API.request("/api/accounts/sync-all", { method: "POST", body: {} }),

  listMessages: (params = {}, signal = undefined) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "" && v !== false) {
        qs.set(k, String(v));
      }
    });
    return API.request(`/api/messages?${qs.toString()}`, { signal });
  },
  getMessage: (id, allowRemoteImages = false, signal = undefined) =>
    API.request(`/api/messages/${id}${allowRemoteImages ? "?allow_remote_images=1" : ""}`, { signal }),
  patchMessage: (id, payload) => API.request(`/api/messages/${id}`, { method: "PATCH", body: payload }),
  deleteMessage: (id, permanent = false) =>
    API.request(`/api/messages/${id}${permanent ? "?permanent=1" : ""}`, { method: "DELETE" }),
  bulkMessages: (ids, action) => API.request("/api/messages/bulk", { method: "POST", body: { ids, action } }),
  sendEmail: (payload) => API.request("/api/messages/send", { method: "POST", body: payload }),

  listDrafts: (accountId = null, signal = undefined) =>
    API.request(`/api/drafts${accountId ? `?account_id=${encodeURIComponent(accountId)}` : ""}`, { signal }),
  saveDraft: (payload) => API.request("/api/drafts", { method: "POST", body: payload }),
  deleteDraft: (id) => API.request(`/api/drafts/${id}`, { method: "DELETE" }),

  listRules: () => API.request("/api/rules"),
  createRule: (payload) => API.request("/api/rules", { method: "POST", body: payload }),
  updateRule: (id, payload) => API.request(`/api/rules/${id}`, { method: "PUT", body: payload }),
  deleteRule: (id) => API.request(`/api/rules/${id}`, { method: "DELETE" }),
  reclassifyAll: () => API.request("/api/rules/reclassify", { method: "POST", body: {} }),

  getStats: () => API.request("/api/stats"),
  updateSettings: (payload) => API.request("/api/settings", { method: "PUT", body: payload }),
  resetDemo: () => API.request("/api/demo/reset", { method: "POST", body: {} }),
  clearDemo: () => API.request("/api/demo/clear", { method: "POST", body: {} }),
};
