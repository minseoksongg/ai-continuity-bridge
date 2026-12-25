"use strict";

function toast(msg) {
  const el = document.getElementById("sp-toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 2300);
}

function esc(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

async function refreshPanel() {
  const statusEl = document.getElementById("sp-status");
  const listEl = document.getElementById("sp-sessions");
  const resp = await chrome.runtime.sendMessage({ type: "LIST_SESSIONS" });
  if (!resp || !resp.ok) {
    statusEl.textContent = "데몬 오프라인 — 데스크톱 앱을 실행하세요";
    listEl.innerHTML = "";
    return;
  }

  const sessions = resp.data.sessions || [];
  statusEl.textContent = `연결됨 · 세션 ${sessions.length}개`;
  listEl.innerHTML = sessions
    .slice(0, 30)
    .map(
      (s) => `
      <div class="sp-card">
        <div class="sp-card-meta">
          <span><strong>${esc(s.source)}</strong> (${esc(s.account_hint || "local")})</span>
          <span>대화 ${s.episode_count || 0}회</span>
        </div>
        <div class="sp-card-title">${esc(s.title)}</div>
        <div class="sp-card-actions">
          <button class="btn primary act-inject" data-sid="${esc(s.session_id)}">현재 탭 주입</button>
          <button class="btn sec act-copy" data-sid="${esc(s.session_id)}">패킷 복사</button>
        </div>
      </div>
    `
    )
    .join("");

  listEl.querySelectorAll(".act-inject").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const r = await chrome.runtime.sendMessage({
        type: "INJECT_INTO_ACTIVE_TAB",
        sessionId: btn.dataset.sid,
        recentEpisodes: 6,
        attachFile: true,
        autoSubmit: false,
      });
      toast(r && r.ok ? "현재 탭에 이어받기 주입됨" : `오류: ${r?.error}`);
    });
  });

  listEl.querySelectorAll(".act-copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const r = await chrome.runtime.sendMessage({
        type: "GET_HANDOFF",
        sessionId: btn.dataset.sid,
        recentEpisodes: 6,
      });
      if (r && r.ok) {
        await navigator.clipboard.writeText(r.data.prompt_capsule);
        toast("이어받기 패킷이 복사되었습니다.");
      }
    });
  });
}

async function runSearch() {
  const q = document.getElementById("sp-search-q").value.trim();
  const out = document.getElementById("sp-search-out");
  if (!q) {
    out.classList.add("hidden");
    return;
  }
  const resp = await chrome.runtime.sendMessage({
    type: "SEARCH_VAULT",
    query: q,
    limit: 6,
  });
  if (resp && resp.ok) {
    out.classList.remove("hidden");
    out.textContent = resp.data.evidence_reply_markdown;
    await navigator.clipboard.writeText(resp.data.evidence_reply_markdown);
    toast("검색 결과가 클립보드에 복사되었습니다.");
  }
}

document.getElementById("sp-refresh").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "TRIGGER_LOCAL_SYNC" });
  await refreshPanel();
  toast("동기화됨");
});

document.getElementById("sp-btn-search").addEventListener("click", runSearch);
document.getElementById("sp-search-q").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runSearch();
});

refreshPanel();
