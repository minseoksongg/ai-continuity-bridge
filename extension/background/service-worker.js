"use strict";

const DEFAULT_DAEMON_URL = "http://[::1]:8765";

async function loadLocalBridgeConfig() {
  try {
    const res = await fetch(chrome.runtime.getURL("local_bridge_config.json"), {
      cache: "no-store",
    });
    if (res.ok) {
      const cfg = await res.json();
      if (cfg && typeof cfg === "object") return cfg;
    }
  } catch (_) {}
  return {};
}

async function getConnectionInfo() {
  const stored = await chrome.storage.local.get(["daemonUrl", "localToken"]);
  const bundled = await loadLocalBridgeConfig();
  const base = (stored.daemonUrl || bundled.daemonUrl || DEFAULT_DAEMON_URL).replace(/\/+$/, "");
  const token = stored.localToken || bundled.token || "";
  return { base, token };
}

async function daemonFetch(path, options = {}) {
  const { base, token } = await getConnectionInfo();
  const headers = {
    "Content-Type": "application/json",
    "X-Continuity-Client": "mv3-extension",
    ...(options.headers || {}),
  };
  if (token) {
    headers["X-Continuity-Token"] = token;
  }
  const res = await fetch(`${base}${path}`, {
    ...options,
    headers,
  });
  const data = await res.json();
  if (!res.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

async function refreshHealthBadge() {
  try {
    const health = await daemonFetch("/api/health");
    await chrome.action.setBadgeText({ text: "ON" });
    await chrome.action.setBadgeBackgroundColor({ color: "#4d825d" });
    await chrome.storage.local.set({ daemonOnline: true, lastHealth: health });
  } catch (_) {
    await chrome.action.setBadgeText({ text: "OFF" });
    await chrome.action.setBadgeBackgroundColor({ color: "#b8423b" });
    await chrome.storage.local.set({ daemonOnline: false });
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  const existing = await chrome.storage.local.get(["profileLabel", "daemonUrl"]);
  if (!existing.profileLabel) {
    const rand = Math.random().toString(36).slice(2, 6).toUpperCase();
    await chrome.storage.local.set({ profileLabel: `profile-${rand}` });
  }
  if (!existing.daemonUrl || existing.daemonUrl === "http://127.0.0.1:8765") {
    await chrome.storage.local.set({ daemonUrl: DEFAULT_DAEMON_URL });
  }
  await chrome.alarms.create("continuity-health", { periodInMinutes: 1 });
  await refreshHealthBadge();
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "continuity-health") {
    await refreshHealthBadge();
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    try {
      if (message.type === "DAEMON_HEALTH") {
        const data = await daemonFetch("/api/health");
        await refreshHealthBadge();
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "INGEST_BROWSER_SESSION") {
        const { profileLabel = "browser" } = await chrome.storage.local.get("profileLabel");
        const payload = {
          ...message.payload,
          account_hint: message.payload.account_hint
            ? `${profileLabel}/${message.payload.account_hint}`
            : profileLabel,
        };
        const data = await daemonFetch("/api/ingest/browser", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        await chrome.storage.local.set({
          lastCapturedSessionId: data.session_id,
          lastCapturedAt: new Date().toISOString(),
        });
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "LIST_SESSIONS") {
        const src = message.source ? `?source=${encodeURIComponent(message.source)}` : "";
        const data = await daemonFetch(`/api/sessions${src}`);
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "GET_HANDOFF") {
        const eps = Number(message.recentEpisodes || message.recentTurns || 6);
        const data = await daemonFetch(
          `/api/handoff/${encodeURIComponent(message.sessionId)}?recent_episodes=${eps}&target=browser`
        );
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "SEARCH_VAULT") {
        const qs = new URLSearchParams({
          q: String(message.query || ""),
          limit: String(message.limit || 6),
        });
        if (message.sessionId) {
          qs.set("session_id", message.sessionId);
        }
        const data = await daemonFetch(`/api/search?${qs.toString()}`);
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "TRIGGER_LOCAL_SYNC") {
        const data = await daemonFetch("/api/sync", { method: "POST" });
        sendResponse({ ok: true, data });
        return;
      }

      if (message.type === "INJECT_INTO_ACTIVE_TAB") {
        const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
        if (!tab || !tab.id) {
          throw new Error("활성 브라우저 탭을 찾을 수 없습니다.");
        }
        const handoff = await daemonFetch(
          `/api/handoff/${encodeURIComponent(message.sessionId)}?recent_episodes=${Number(
            message.recentEpisodes || 6
          )}&target=browser`
        );
        const resp = await chrome.tabs.sendMessage(tab.id, {
          type: "APPLY_HANDOFF_TO_DOM",
          handoff,
          attachFile: message.attachFile !== false,
          autoSubmit: Boolean(message.autoSubmit),
        });
        sendResponse({ ok: true, data: resp });
        return;
      }

      sendResponse({ ok: false, error: `Unknown message type: ${message.type}` });
    } catch (err) {
      sendResponse({ ok: false, error: err.message || String(err) });
    }
  })();
  return true;
});
