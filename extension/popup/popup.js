"use strict";

let cachedWindowId = null;

function setMsg(text) {
  document.getElementById("msg").textContent = text;
}

async function initPopup() {
  const win = await chrome.windows.getCurrent();
  cachedWindowId = win.id;

  const { profileLabel = "" } = await chrome.storage.local.get("profileLabel");
  document.getElementById("profile-label").value = profileLabel;

  const healthResp = await chrome.runtime.sendMessage({ type: "DAEMON_HEALTH" });
  const dot = document.getElementById("status-dot");
  const badge = document.getElementById("daemon-badge");
  const selectEl = document.getElementById("session-select");

  if (!healthResp || !healthResp.ok) {
    dot.classList.add("offline");
    badge.textContent = "데몬 오프라인";
    selectEl.innerHTML = `<option value="">데스크톱 앱 또는 start_silent.bat을 실행하세요</option>`;
    return;
  }

  dot.classList.add("online");
  badge.textContent = `${healthResp.data.session_count}개 세션`;

  const listResp = await chrome.runtime.sendMessage({ type: "LIST_SESSIONS" });
  const sessions = listResp?.data?.sessions || [];
  if (!sessions.length) {
    selectEl.innerHTML = `<option value="">저장된 세션 없음</option>`;
    return;
  }

  selectEl.innerHTML = sessions
    .slice(0, 35)
    .map(
      (s) =>
        `<option value="${s.session_id}">[${s.source}] ${s.title.slice(0, 34)} (대화 ${
          s.episode_count || 0
        }회)</option>`
    )
    .join("");
}

document.getElementById("btn-save-profile").addEventListener("click", async () => {
  const val = document.getElementById("profile-label").value.trim() || "default-profile";
  await chrome.storage.local.set({ profileLabel: val });
  setMsg(`프로필 별칭 '${val}' 저장됨`);
});

document.getElementById("btn-inject").addEventListener("click", async () => {
  const sid = document.getElementById("session-select").value;
  if (!sid) return;
  const attachFile = document.getElementById("chk-attach").checked;
  setMsg("이어받기 패킷 생성 및 현재 탭 주입 중...");
  const resp = await chrome.runtime.sendMessage({
    type: "INJECT_INTO_ACTIVE_TAB",
    sessionId: sid,
    recentEpisodes: 6,
    attachFile,
    autoSubmit: false,
  });
  if (resp && resp.ok) {
    setMsg("주입됨. 채팅 입력창을 확인하고 전송하세요.");
  } else {
    setMsg(`주입 오류 (Claude/Gemini/ChatGPT 탭인지 확인): ${resp?.error || "오류"}`);
  }
});

document.getElementById("btn-capture-now").addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !tab.id) return;
  try {
    await chrome.tabs.sendMessage(tab.id, { type: "FORCE_CAPTURE_NOW" });
    await chrome.runtime.sendMessage({ type: "TRIGGER_LOCAL_SYNC" });
    setMsg("현재 탭 및 로컬 세션 동기화됨");
    await initPopup();
  } catch (_) {
    setMsg("현재 탭은 지원되는 대화 화면이 아닙니다.");
  }
});

document.getElementById("btn-open-sidepanel").addEventListener("click", () => {
  if (cachedWindowId !== null) {
    chrome.sidePanel.open({ windowId: cachedWindowId });
    window.close();
  }
});

document.getElementById("btn-open-dashboard").addEventListener("click", async () => {
  const { daemonUrl = "http://[::1]:8765" } = await chrome.storage.local.get("daemonUrl");
  await chrome.tabs.create({ url: daemonUrl });
});

initPopup();
