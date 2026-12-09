const DEFAULT_SERVER_URL = "http://127.0.0.1:18765";

const els = {
  mcpPill: document.getElementById("mcp-pill"),
  browserCookieStatus: document.getElementById("browser-cookie-status"),
  remoteCookieStatus: document.getElementById("remote-cookie-status"),
  lastSyncTime: document.getElementById("last-sync-time"),
  statusMessage: document.getElementById("status-message"),
  serverUrl: document.getElementById("server-url"),
  syncToken: document.getElementById("sync-token"),
  autoSync: document.getElementById("auto-sync"),
  btnSync: document.getElementById("btn-sync"),
  btnOpenDhu: document.getElementById("btn-open-dhu"),
  btnClear: document.getElementById("btn-clear"),
};

function sendMessage(payload) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(payload, resolve);
  });
}

async function saveSettings() {
  const serverUrl = (els.serverUrl.value || DEFAULT_SERVER_URL).trim().replace(/\/+$/, "");
  const syncToken = (els.syncToken.value || "").trim();
  const autoSync = els.autoSync.checked;
  await chrome.storage.local.set({ serverUrl, syncToken, autoSync });
}

function renderStatus(state) {
  if (!state) return;

  els.serverUrl.value = state.config?.serverUrl || DEFAULT_SERVER_URL;
  els.syncToken.value = state.config?.syncToken || "";
  els.autoSync.checked = state.config?.autoSync !== false;

  const { hasJsession, hasNodeCookie, names } = state.browserCookies || {};
  if (hasJsession) {
    els.browserCookieStatus.textContent = hasNodeCookie
      ? `就绪 (${names.join(", ")})`
      : `含 JSESSIONID (缺 newjwgl)`;
  } else {
    els.browserCookieStatus.textContent = "未登录 / 无 JSESSIONID";
  }

  if (state.health?.reachable) {
    const remoteReady = Boolean(state.health.data?.ready);
    els.mcpPill.textContent = remoteReady ? "MCP 已就绪" : "MCP 在线·待同步";
    els.mcpPill.className = `pill ${remoteReady ? "pill-ok" : "pill-warn"}`;
    els.remoteCookieStatus.textContent = remoteReady
      ? `已就绪 (${(state.health.data?.cookie_names || []).join(", ")})`
      : `未就绪 (${state.health.data?.status || "missing"})`;
    els.statusMessage.textContent =
      state.health.data?.message || state.lastSync?.message || "MCP 服务连接正常。";
  } else {
    els.mcpPill.textContent = "MCP 未连接";
    els.mcpPill.className = "pill pill-muted";
    els.remoteCookieStatus.textContent = "不可达";
    els.statusMessage.textContent =
      state.lastSync?.message ||
      `无法连接 ${state.config?.serverUrl || DEFAULT_SERVER_URL}，请先启动 DHULessonMCP。`;
  }

  els.lastSyncTime.textContent = state.lastSync?.timestamp || "尚未同步";
}

async function refresh() {
  const state = await sendMessage({ type: "GET_STATUS" });
  renderStatus(state);
}

els.serverUrl.addEventListener("change", async () => {
  await saveSettings();
  await refresh();
});

els.syncToken.addEventListener("change", async () => {
  await saveSettings();
  await refresh();
});

els.autoSync.addEventListener("change", saveSettings);

els.btnSync.addEventListener("click", async () => {
  els.btnSync.disabled = true;
  els.btnSync.textContent = "同步中...";
  try {
    await saveSettings();
    const res = await sendMessage({ type: "SYNC_NOW" });
    if (res?.message) {
      els.statusMessage.textContent = res.message;
    }
    await refresh();
  } finally {
    els.btnSync.disabled = false;
    els.btnSync.textContent = "立即同步 Cookie";
  }
});

els.btnOpenDhu.addEventListener("click", () => {
  chrome.tabs.create({ url: "https://jwgl.dhu.edu.cn/dhu/" });
});

els.btnClear.addEventListener("click", async () => {
  els.btnClear.disabled = true;
  try {
    await saveSettings();
    await sendMessage({ type: "CLEAR_REMOTE" });
    await refresh();
  } finally {
    els.btnClear.disabled = false;
  }
});

refresh();
