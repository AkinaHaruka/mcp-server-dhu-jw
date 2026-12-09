const DHU_TARGET_URL = "https://jwgl.dhu.edu.cn/dhu/";
const DHU_HOST = "jwgl.dhu.edu.cn";
const DEFAULT_SERVER_URL = "http://127.0.0.1:18765";
const SYNC_ALARM_NAME = "dhu-cookie-periodic-sync";

async function getConfig() {
  const data = await chrome.storage.local.get({
    serverUrl: DEFAULT_SERVER_URL,
    syncToken: "",
    autoSync: true,
  });
  return {
    serverUrl: (data.serverUrl || DEFAULT_SERVER_URL).trim().replace(/\/+$/, ""),
    syncToken: (data.syncToken || "").trim(),
    autoSync: data.autoSync !== false,
  };
}

function buildHeaders(syncToken, includeJson = false) {
  const headers = {};
  if (includeJson) {
    headers["Content-Type"] = "application/json";
  }
  if (syncToken) {
    headers["X-DHU-Token"] = syncToken;
  }
  return headers;
}

async function readDhuCookies() {
  // Fetch all cookies Chrome would send to https://jwgl.dhu.edu.cn/dhu/
  // This includes Path=/dhu (e.g. JSESSIONID) and Path=/ (e.g. newjwgl).
  const cookies = await chrome.cookies.getAll({ url: DHU_TARGET_URL });
  // Prefer more specific paths (e.g. /dhu over /) if duplicate names exist.
  cookies.sort((a, b) => (a.path || "").length - (b.path || "").length);

  const cookieMap = {};
  for (const c of cookies) {
    if (c.name && c.value) {
      cookieMap[c.name] = c.value;
    }
  }
  return cookieMap;
}

async function setBadge(state) {
  if (state === "ready") {
    await chrome.action.setBadgeText({ text: "OK" });
    await chrome.action.setBadgeBackgroundColor({ color: "#16a34a" });
  } else if (state === "offline") {
    await chrome.action.setBadgeText({ text: "OFF" });
    await chrome.action.setBadgeBackgroundColor({ color: "#64748b" });
  } else {
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.action.setBadgeBackgroundColor({ color: "#ea580c" });
  }
}

async function saveLastSync(result) {
  await chrome.storage.local.set({ lastSync: result });
}

async function syncCookiesToMcp(reason = "manual") {
  const config = await getConfig();
  const cookies = await readDhuCookies();
  const cookieNames = Object.keys(cookies).sort();
  const hasJsession = Boolean(cookies.JSESSIONID);
  const timestamp = new Date().toLocaleString("zh-CN", { hour12: false });

  if (!hasJsession) {
    const result = {
      ok: false,
      state: "no-cookie",
      reason,
      timestamp,
      cookieNames,
      message: "未在浏览器中找到 JSESSIONID，请先登录教务系统（jwgl.dhu.edu.cn）。",
    };
    await setBadge("missing");
    await saveLastSync(result);
    return result;
  }

  try {
    const resp = await fetch(`${config.serverUrl}/cookie`, {
      method: "POST",
      headers: buildHeaders(config.syncToken, true),
      body: JSON.stringify({ cookies }),
    });

    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      const result = {
        ok: false,
        state: "error",
        reason,
        timestamp,
        cookieNames,
        message: data.error || `同步失败（HTTP ${resp.status}）`,
      };
      await setBadge("missing");
      await saveLastSync(result);
      return result;
    }

    const result = {
      ok: true,
      state: data.ready ? "ready" : "incomplete",
      reason,
      timestamp,
      cookieNames,
      hasNodeCookie: Boolean(cookies.newjwgl),
      message: data.message || "Cookie 已成功同步到本地 MCP 服务器。",
    };
    await setBadge(data.ready ? "ready" : "missing");
    await saveLastSync(result);
    return result;
  } catch (err) {
    const result = {
      ok: false,
      state: "offline",
      reason,
      timestamp,
      cookieNames,
      message: `无法连接本地 MCP 服务器（${config.serverUrl}）：${err?.message || err}`,
    };
    await setBadge("offline");
    await saveLastSync(result);
    return result;
  }
}

async function checkMcpHealth() {
  const config = await getConfig();
  try {
    const resp = await fetch(`${config.serverUrl}/health`, {
      method: "GET",
      headers: buildHeaders(config.syncToken, false),
    });
    const data = await resp.json().catch(() => ({}));
    return { reachable: resp.ok, status: resp.status, data };
  } catch (err) {
    return { reachable: false, error: err?.message || String(err) };
  }
}

async function clearRemoteCookie() {
  const config = await getConfig();
  try {
    const resp = await fetch(`${config.serverUrl}/cookie`, {
      method: "DELETE",
      headers: buildHeaders(config.syncToken, false),
    });
    const data = await resp.json().catch(() => ({}));
    await setBadge("missing");
    return { ok: resp.ok, data };
  } catch (err) {
    return { ok: false, error: err?.message || String(err) };
  }
}

function ensurePeriodicAlarm() {
  chrome.alarms.create(SYNC_ALARM_NAME, { periodInMinutes: 1 });
}

chrome.runtime.onInstalled.addListener(() => {
  ensurePeriodicAlarm();
  syncCookiesToMcp("installed");
});

chrome.runtime.onStartup.addListener(() => {
  ensurePeriodicAlarm();
  syncCookiesToMcp("startup");
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name !== SYNC_ALARM_NAME) return;
  const config = await getConfig();
  if (config.autoSync) {
    await syncCookiesToMcp("alarm");
  }
});

chrome.cookies.onChanged.addListener(async (changeInfo) => {
  const domain = (changeInfo.cookie?.domain || "").replace(/^\./, "");
  if (domain !== DHU_HOST) return;

  const config = await getConfig();
  if (!config.autoSync) return;

  await syncCookiesToMcp(changeInfo.removed ? "cookie-removed" : "cookie-changed");
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    if (message?.type === "SYNC_NOW") {
      sendResponse(await syncCookiesToMcp("popup-manual"));
    } else if (message?.type === "GET_STATUS") {
      const [config, cookies, health, stored] = await Promise.all([
        getConfig(),
        readDhuCookies(),
        checkMcpHealth(),
        chrome.storage.local.get({ lastSync: null }),
      ]);
      sendResponse({
        config,
        browserCookies: {
          names: Object.keys(cookies).sort(),
          hasJsession: Boolean(cookies.JSESSIONID),
          hasNodeCookie: Boolean(cookies.newjwgl),
        },
        health,
        lastSync: stored.lastSync,
      });
    } else if (message?.type === "CLEAR_REMOTE") {
      sendResponse(await clearRemoteCookie());
    } else {
      sendResponse({ ok: false, error: "Unknown message type" });
    }
  })();
  return true;
});
