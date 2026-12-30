"use strict";

const HUE_PRESETS = [
  { hue: 218, name: "청회" },
  { hue: 75, name: "황동" },
  { hue: 155, name: "청자" },
  { hue: 45, name: "호박" },
  { hue: 8, name: "단청" },
];

const state = {
  tab: "handoff",
  look: localStorage.getItem("acb_look") || "dark",
  hue: Number(localStorage.getItem("acb_hue")) || 218,
  groupByCwd: localStorage.getItem("acb_group_cwd") !== "0",
  collapsedCwds: new Set(),
  sourceFilter: "",
  sessions: [],
  filteredSessions: [],
  currentSessionId: null,
  sessionDetail: null,
  handoffPkg: null,
  handoffOpts: {
    goal: true,
    git: true,
    decisions: true,
    artifacts: true,
    history: true,
    recentEpisodes: 6,
  },
  auditReport: null,
  auditFilter: "all",
  auditTextFilter: "",
  searchMatches: [],
  basketKeys: new Set(),
  health: null,
  desktop: { is_desktop: false },
  cmdkItems: [],
  cmdkIndex: 0,
  sse: null,
};

function hasDesktopApi() {
  return Boolean(window.pywebview && window.pywebview.api);
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderMarkdownSafe(raw) {
  const text = String(raw ?? "").trim();
  if (!text) return "";

  const codeBlocks = [];
  const withTokens = text.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push(`<pre><code data-lang="${esc(lang)}">${esc(code.replace(/\n+$/, ""))}</code></pre>`);
    return `\x00CODEBLOCK_${idx}\x00`;
  });

  const lines = withTokens.split("\n");
  const out = [];
  let inList = false;

  const fmtInline = (s) =>
    esc(s)
      .replace(/`([^`\n]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

  for (const line of lines) {
    const trimmed = line.trim();
    const cbMatch = trimmed.match(/^\x00CODEBLOCK_(\d+)\x00$/);
    if (cbMatch) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      out.push(codeBlocks[Number(cbMatch[1])]);
      continue;
    }
    if (!trimmed) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      continue;
    }
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      const lvl = Math.min(4, hMatch[1].length + 1);
      out.push(`<h${lvl}>${fmtInline(hMatch[2])}</h${lvl}>`);
      continue;
    }
    const liMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (liMatch) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${fmtInline(liMatch[1])}</li>`);
      continue;
    }
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
    out.push(`<p>${fmtInline(line)}</p>`);
  }
  if (inList) out.push("</ul>");

  return out
    .join("")
    .replace(/\x00CODEBLOCK_(\d+)\x00/g, (_, idx) => codeBlocks[Number(idx)] || "");
}

function fmtRelTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  if (diffSec < 60) return "방금";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}분 전`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}시간 전`;
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(
    d.getMinutes()
  ).padStart(2, "0")}`;
}

function fmtShortSrc(src) {
  if (src === "claude-local") return { label: "CLAUDE", cls: "claude" };
  if (src === "claude-web") return { label: "CLAUDE·웹", cls: "claude" };
  if (src === "antigravity") return { label: "AGY", cls: "agy" };
  if (src === "gemini-web") return { label: "GEMINI·웹", cls: "gemini" };
  if (src === "chatgpt-web") return { label: "CHATGPT", cls: "chatgpt" };
  if (src === "codex-local") return { label: "CODEX", cls: "codex" };
  return { label: String(src || "SESSION").toUpperCase(), cls: "" };
}

function fmtCwdGroup(cwd) {
  if (!cwd) return "웹 및 기타 대화";
  const norm = cwd.replace(/\\/g, "/").replace(/\/+$/, "");
  const parts = norm.split("/");
  return parts.length >= 2 ? parts.slice(-2).join("/") : norm;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2200);
}

async function copyWithFeedback(btn, text, toastMsg) {
  await navigator.clipboard.writeText(text);
  if (btn) {
    const prev = btn.textContent;
    btn.textContent = "복사됨";
    btn.classList.add("copied");
    setTimeout(() => {
      btn.textContent = prev;
      btn.classList.remove("copied");
    }, 1200);
  }
  if (toastMsg) showToast(toastMsg);
}

async function saveMarkdown(filename, content) {
  if (hasDesktopApi()) {
    const res = await window.pywebview.api.save_markdown_file(filename, content);
    if (res && res.ok) showToast(`저장됨: ${res.path}`);
    return;
  }
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
  showToast(`${filename} 다운로드됨`);
}

async function apiJson(url, opts = {}) {
  const res = await fetch(url, { credentials: "same-origin", ...opts });
  const data = await res.json();
  if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

/* Theme & Hue Application */
function applyTheme(look, hue, evt = null) {
  state.look = look === "light" ? "light" : "dark";
  state.hue = Number(hue) || 218;
  localStorage.setItem("acb_look", state.look);
  localStorage.setItem("acb_hue", String(state.hue));

  const commit = () => {
    document.documentElement.dataset.look = state.look;
    document.documentElement.style.setProperty("--hue", String(state.hue));
    const icon = document.getElementById("icon-theme");
    if (icon) {
      icon.innerHTML =
        state.look === "light"
          ? `<circle cx="9" cy="9" r="3.6"/><line x1="9" y1="2" x2="9" y2="3.8"/><line x1="9" y1="14.2" x2="9" y2="16"/><line x1="2" y1="9" x2="3.8" y2="9"/><line x1="14.2" y1="9" x2="16" y2="9"/><line x1="4.1" y1="4.1" x2="5.4" y2="5.4"/><line x1="12.6" y1="12.6" x2="13.9" y2="13.9"/><line x1="13.9" y1="4.1" x2="12.6" y2="5.4"/><line x1="5.4" y1="12.6" x2="4.1" y2="13.9"/>`
          : `<path d="M14.5 11.2A6 6 0 0 1 6.8 3.5a6 6 0 1 0 7.7 7.7Z" />`;
    }
    if (hasDesktopApi()) {
      window.pywebview.api.set_window_theme(state.look === "dark");
    }
  };

  if (evt && document.startViewTransition) {
    document.documentElement.style.setProperty("--look-x", `${evt.clientX}px`);
    document.documentElement.style.setProperty("--look-y", `${evt.clientY}px`);
    document.startViewTransition(commit);
  } else {
    commit();
  }
}

applyTheme(state.look, state.hue);

document.getElementById("btn-theme").addEventListener("click", async (e) => {
  const next = state.look === "dark" ? "light" : "dark";
  applyTheme(next, state.hue, e);
  try {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ look: next }),
    });
  } catch (_) {}
  if (state.tab === "settings") renderSettingsTab();
});

/* 3-Pane Splitters & Collapse Controls */
(function initWorkbenchLayout() {
  const shell = document.getElementById("app-shell");
  const spLeft = document.getElementById("splitter-left");
  const spRight = document.getElementById("splitter-right");

  const savedLeft = Number(localStorage.getItem("acb_sidebar_w"));
  if (savedLeft >= 230 && savedLeft <= 520) {
    document.documentElement.style.setProperty("--sidebar-w", `${savedLeft}px`);
  }
  const savedRight = Number(localStorage.getItem("acb_composer_w"));
  if (savedRight >= 300 && savedRight <= 560) {
    document.documentElement.style.setProperty("--composer-w", `${savedRight}px`);
  }
  if (localStorage.getItem("acb_sidebar_collapsed") === "1") {
    shell.classList.add("sidebar-collapsed");
  }
  const savedComposerPref = localStorage.getItem("acb_composer_collapsed");
  if (savedComposerPref === "1" || (savedComposerPref === null && window.innerWidth <= 1160)) {
    shell.classList.add("composer-collapsed");
  }

  document.getElementById("btn-toggle-sidebar").addEventListener("click", () => {
    shell.classList.toggle("sidebar-collapsed");
    localStorage.setItem(
      "acb_sidebar_collapsed",
      shell.classList.contains("sidebar-collapsed") ? "1" : "0"
    );
  });

  const toggleComposer = () => {
    shell.classList.toggle("composer-collapsed");
    localStorage.setItem(
      "acb_composer_collapsed",
      shell.classList.contains("composer-collapsed") ? "1" : "0"
    );
  };
  document.getElementById("btn-toggle-composer").addEventListener("click", toggleComposer);
  document.getElementById("btn-close-composer").addEventListener("click", toggleComposer);

  let dragMode = null;
  spLeft.addEventListener("mousedown", (e) => {
    dragMode = "left";
    spLeft.classList.add("dragging");
    e.preventDefault();
  });
  spRight.addEventListener("mousedown", (e) => {
    dragMode = "right";
    spRight.classList.add("dragging");
    e.preventDefault();
  });
  window.addEventListener("mousemove", (e) => {
    if (dragMode === "left") {
      const w = Math.min(500, Math.max(230, e.clientX));
      document.documentElement.style.setProperty("--sidebar-w", `${w}px`);
      localStorage.setItem("acb_sidebar_w", String(w));
    } else if (dragMode === "right") {
      const w = Math.min(560, Math.max(300, window.innerWidth - e.clientX));
      document.documentElement.style.setProperty("--composer-w", `${w}px`);
      localStorage.setItem("acb_composer_w", String(w));
    }
  });
  window.addEventListener("mouseup", () => {
    if (dragMode) {
      dragMode = null;
      spLeft.classList.remove("dragging");
      spRight.classList.remove("dragging");
    }
  });
})();

function updateComposerVisibility() {
  const shell = document.getElementById("app-shell");
  const userCollapsed = localStorage.getItem("acb_composer_collapsed") === "1";
  if (state.tab !== "handoff") {
    shell.classList.add("composer-collapsed");
  } else if (!userCollapsed) {
    shell.classList.remove("composer-collapsed");
  }
}

function switchTab(tabName) {
  state.tab = tabName;
  document.querySelectorAll(".seg-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  ["handoff", "audit", "search", "settings"].forEach((t) => {
    document.getElementById(`tab-${t}`).classList.toggle("hidden", t !== tabName);
  });
  updateComposerVisibility();

  if (tabName === "handoff" && state.currentSessionId) renderHandoffTab(state.currentSessionId);
  else if (tabName === "audit" && state.currentSessionId) renderAuditTab(state.currentSessionId);
  else if (tabName === "search") document.getElementById("vault-search-input").focus();
  else if (tabName === "settings") renderSettingsTab();
}

document.querySelectorAll(".seg-tab").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

/* SVG Context Growth Sparkline */
function renderContextSparklineSvg(curve, compactions = []) {
  const pts = (curve || []).filter((c) => Number(c.peak_context_tokens || 0) > 0);
  if (pts.length < 2) return "";

  const w = 680;
  const h = 50;
  const maxTok = Math.max(...pts.map((p) => p.peak_context_tokens), 200000);
  const coords = pts.map((p, i) => {
    const x = Math.round((i / (pts.length - 1)) * (w - 16) + 8);
    const y = Math.round(h - 6 - (p.peak_context_tokens / maxTok) * (h - 14));
    return { x, y, ep: p.episode_index, tok: p.peak_context_tokens, cmp: p.is_compaction };
  });

  const lineD = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x},${c.y}`).join(" ");
  const areaD = `${lineD} L${coords[coords.length - 1].x},${h - 4} L${coords[0].x},${h - 4} Z`;

  const markers = coords
    .filter((c, i) => c.cmp || i === coords.length - 1)
    .map(
      (c) =>
        `<circle class="spark-pt" data-ep="${c.ep}" cx="${c.x}" cy="${c.y}" r="${c.cmp ? 3.5 : 2.8}" fill="${
          c.cmp ? "var(--bad)" : "var(--key)"
        }"><title>Ep #${c.ep} · ${(c.tok / 1000).toFixed(1)}k 토큰${c.cmp ? " (압축)" : ""}</title></circle>`
    )
    .join("");

  return `
    <div class="sparkline-box">
      <div class="sparkline-head">
        <span>컨텍스트 점유 추이 (클릭 시 해당 에피소드 이동)</span>
        <span class="mono">최대 ${(maxTok / 1000).toFixed(0)}k tok · 압축 ${compactions.length || pts.filter((p) => p.is_compaction).length}회</span>
      </div>
      <svg class="sparkline-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" data-count="${pts.length}">
        <path d="${areaD}" fill="var(--key-soft)" />
        <path d="${lineD}" fill="none" stroke="var(--key)" stroke-width="1.6" />
        ${markers}
      </svg>
    </div>
  `;
}

/* Session List Rendering (Flat or Grouped by Working Directory) */
function renderSessionRowHtml(s) {
  const isAct = s.session_id === state.currentSessionId;
  const srcInfo = fmtShortSrc(s.source);
  const dotCls = s.status === "busy" ? "busy" : s.status === "active" ? "live" : "";
  const cmp = Number(s.compaction_count || 0);
  const epCnt = Number(s.episode_count || 0);
  const toolCnt = Number(s.tool_step_count || 0);
  const peakPct = s.peak_context_tokens ? Math.min(100, Math.round((s.peak_context_tokens / 200000) * 100)) : 0;

  return `
    <div class="session-row ${isAct ? "active" : ""}" data-sid="${esc(s.session_id)}">
      <div class="srow-top">
        <div class="srow-left">
          <span class="status-dot ${dotCls}"></span>
          <span class="src-tag ${srcInfo.cls}">${srcInfo.label}</span>
          ${s.status === "busy" ? `<span class="cmp-badge">실행중</span>` : ""}
        </div>
        <span class="srow-time">${esc(fmtRelTime(s.updated_at))}</span>
      </div>
      <div class="srow-title">${esc(s.title)}</div>
      <div class="srow-metrics">
        <span>대화 ${epCnt}회</span>
        ${toolCnt > 0 ? `<span>· 도구 ${toolCnt}</span>` : ""}
        ${s.artifact_count ? `<span>· 문서 ${s.artifact_count}</span>` : ""}
        ${cmp > 0 ? `<span class="cmp-badge">압축 ${cmp}</span>` : ""}
      </div>
      ${
        peakPct > 0
          ? `<div class="mini-ctx-track" title="최대 컨텍스트 ${(s.peak_context_tokens / 1000).toFixed(0)}k"><div class="mini-ctx-fill" style="width:${peakPct}%;"></div></div>`
          : ""
      }
    </div>
  `;
}

function renderSessionList() {
  const q = document.getElementById("session-title-filter").value.trim().toLowerCase();
  state.filteredSessions = state.sessions.filter((s) => {
    if (state.sourceFilter && s.source !== state.sourceFilter) return false;
    if (!q) return true;
    return (
      (s.title || "").toLowerCase().includes(q) ||
      (s.session_id || "").toLowerCase().includes(q) ||
      (s.cwd || "").toLowerCase().includes(q)
    );
  });

  const listEl = document.getElementById("session-list");
  const prevScroll = listEl.scrollTop;
  if (!state.filteredSessions.length) {
    listEl.innerHTML = `<div class="empty-state">조건에 맞는 세션이 없습니다.</div>`;
    return;
  }

  if (!state.groupByCwd) {
    listEl.innerHTML = state.filteredSessions.map(renderSessionRowHtml).join("");
  } else {
    const groups = new Map();
    for (const s of state.filteredSessions) {
      const g = fmtCwdGroup(s.cwd);
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(s);
    }
    const htmlParts = [];
    for (const [gName, items] of groups.entries()) {
      const collapsed = state.collapsedCwds.has(gName);
      htmlParts.push(`
        <div class="cwd-group-header" data-gname="${esc(gName)}">
          <span>${collapsed ? "▸" : "▾"} ${esc(gName)}</span>
          <span class="mono">${items.length}</span>
        </div>
      `);
      if (!collapsed) {
        htmlParts.push(...items.map(renderSessionRowHtml));
      }
    }
    listEl.innerHTML = htmlParts.join("");
    listEl.querySelectorAll(".cwd-group-header").forEach((hdr) => {
      hdr.addEventListener("click", () => {
        const g = hdr.dataset.gname;
        if (state.collapsedCwds.has(g)) state.collapsedCwds.delete(g);
        else state.collapsedCwds.add(g);
        renderSessionList();
      });
    });
  }

  listEl.querySelectorAll(".session-row").forEach((el) => {
    el.addEventListener("click", () => selectSession(el.dataset.sid));
  });
  listEl.scrollTop = prevScroll;
}

document.getElementById("btn-group-cwd").addEventListener("click", (e) => {
  state.groupByCwd = !state.groupByCwd;
  localStorage.setItem("acb_group_cwd", state.groupByCwd ? "1" : "0");
  e.currentTarget.classList.toggle("active", state.groupByCwd);
  renderSessionList();
});
document.getElementById("btn-group-cwd").classList.toggle("active", state.groupByCwd);

document.querySelectorAll("#source-pills .src-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    state.sourceFilter = chip.dataset.source;
    document
      .querySelectorAll("#source-pills .src-chip")
      .forEach((c) => c.classList.toggle("active", c === chip));
    renderSessionList();
  });
});

async function loadSessions(preserveDetail = false) {
  try {
    const [health, data] = await Promise.all([
      apiJson("/api/health"),
      apiJson("/api/sessions?limit=160"),
    ]);
    state.health = health;
    state.sessions = data.sessions || [];
    if (health.settings) {
      if (!localStorage.getItem("acb_look") && health.settings.look) {
        applyTheme(health.settings.look, health.settings.hue || state.hue);
      }
    }
    document.getElementById("live-dot").classList.add("live");
    const syncTime = health.last_sync_at
      ? new Date(health.last_sync_at).toLocaleTimeString()
      : "-";
    document.getElementById("sync-status").textContent = `${health.session_count}개 세션 · ${syncTime}`;

    renderSessionList();
    if (!state.currentSessionId && state.sessions.length > 0) {
      await selectSession(state.sessions[0].session_id);
    } else if (preserveDetail && state.currentSessionId) {
      if (state.tab === "handoff") await renderHandoffTab(state.currentSessionId);
      else if (state.tab === "audit") await renderAuditTab(state.currentSessionId);
    }
  } catch (err) {
    document.getElementById("live-dot").classList.remove("live");
    document.getElementById("sync-status").textContent = `연결 끊김 (${err.message})`;
  }
}

/* Real-time SSE Subscription (Replaces blind 6s DOM polling) */
function connectEventStream() {
  if (state.sse) state.sse.close();
  const es = new EventSource("/api/events");
  state.sse = es;
  es.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "sync" || msg.type === "ingest" || msg.type === "decision") {
        loadSessions(msg.session_id === state.currentSessionId || msg.type === "sync");
      }
    } catch (_) {}
  };
  es.onerror = () => {
    document.getElementById("live-dot").classList.remove("live");
  };
}

async function selectSession(sessionId, scrollEpisodeIdx = null) {
  state.currentSessionId = sessionId;
  renderSessionList();
  const activeRow = document.querySelector(`.session-row[data-sid="${CSS.escape(sessionId)}"]`);
  if (activeRow) activeRow.scrollIntoView({ block: "nearest" });

  if (state.tab === "audit") {
    await renderAuditTab(sessionId);
  } else {
    if (state.tab !== "handoff") switchTab("handoff");
    await renderHandoffTab(sessionId, scrollEpisodeIdx);
  }
}

/* Docked Handoff Composer Refresh */
async function refreshHandoffComposer(sessionId) {
  if (!sessionId) return;
  const o = state.handoffOpts;
  const qs = new URLSearchParams({
    recent_episodes: String(o.recentEpisodes),
    goal: o.goal ? "1" : "0",
    git: o.git ? "1" : "0",
    decisions: o.decisions ? "1" : "0",
    artifacts: o.artifacts ? "1" : "0",
    history: o.history ? "1" : "0",
  });
  const pkg = await apiJson(`/api/handoff/${encodeURIComponent(sessionId)}?${qs.toString()}`);
  if (state.currentSessionId !== sessionId) return;
  state.handoffPkg = pkg;

  const editor = document.getElementById("composer-editor");
  editor.value = pkg.prompt_capsule;
  updateComposerTokenMeter(editor.value);
}

function updateComposerTokenMeter(text) {
  const ko = (text.match(/[가-힣]/g) || []).length;
  const estTok = Math.round(ko * 0.92 + Math.max(0, text.length - ko) * 0.27);
  const kb = (new Blob([text]).size / 1024).toFixed(1);
  document.getElementById("composer-token-label").textContent = `예상 ${estTok.toLocaleString()} 토큰`;
  document.getElementById("composer-size-label").textContent = `${kb} KB`;
  const pct = Math.min(100, Math.round((estTok / 12000) * 100));
  document.getElementById("composer-token-fill").style.width = `${pct}%`;
}

document.getElementById("composer-editor").addEventListener("input", (e) => {
  updateComposerTokenMeter(e.target.value);
});

document.querySelectorAll("[data-hopt]").forEach((chk) => {
  chk.addEventListener("change", () => {
    state.handoffOpts[chk.dataset.hopt] = chk.checked;
    if (state.currentSessionId) refreshHandoffComposer(state.currentSessionId);
  });
});

document.getElementById("sel-recent-episodes").addEventListener("change", (e) => {
  state.handoffOpts.recentEpisodes = Number(e.target.value) || 6;
  if (state.currentSessionId) refreshHandoffComposer(state.currentSessionId);
});

document.getElementById("btn-copy-prompt").addEventListener("click", (e) => {
  const val = document.getElementById("composer-editor").value;
  if (val) copyWithFeedback(e.currentTarget, val, "이어받기 패킷이 클립보드에 복사되었습니다.");
});

document.getElementById("btn-save-vault").addEventListener("click", () => {
  if (!state.handoffPkg) return;
  saveMarkdown(state.handoffPkg.vault_filename, state.handoffPkg.vault_markdown);
});

document.getElementById("btn-copy-both").addEventListener("click", (e) => {
  if (!state.handoffPkg) return;
  const val = document.getElementById("composer-editor").value;
  copyWithFeedback(
    e.currentTarget,
    `${val}\n\n---\n\n${state.handoffPkg.vault_markdown}`,
    "패킷과 보관소 원문이 함께 복사되었습니다."
  );
});

/* Tab 1: Episode-Grouped Session View */
function renderEpisodeCardHtml(ep, sessionId) {
  if (ep.is_compaction) {
    return `
      <article class="ep-card is-compaction" id="ep-card-${ep.episode_index}">
        <div class="ep-header">
          <span>Episode #${ep.episode_index} · 컨텍스트 압축 요약 (Turn #${ep.start_turn_index})</span>
          <span>${esc(ep.ended_at ? new Date(ep.ended_at).toLocaleString() : "")}</span>
        </div>
        <div class="ep-asst-block">
          <div class="md-body">${renderMarkdownSafe(ep.assistant_content.slice(0, 3200))}</div>
        </div>
      </article>
    `;
  }

  const toolBrief = (ep.tool_summary || [])
    .slice(0, 5)
    .map((t) => `${t.name}×${t.count}`)
    .join(", ");
  const hasExec = ep.tool_step_count > 0 || ep.thinking_chars > 0 || (ep.tool_errors || []).length > 0;
  const filesHtml = (ep.files_touched || []).length
    ? `<div class="file-chip-row">${ep.files_touched
        .map((f) => `<span class="file-chip">${esc(f.split(/[\\/]/).pop() || f)}</span>`)
        .join("")}</div>`
    : "";

  return `
    <article class="ep-card" id="ep-card-${ep.episode_index}">
      <div class="ep-header">
        <span>Episode #${ep.episode_index} (Turns #${ep.start_turn_index}~#${ep.end_turn_index})${
          ep.peak_context_tokens ? ` · ${(ep.peak_context_tokens / 1000).toFixed(1)}k ctx` : ""
        }</span>
        <div class="row-gap">
          <span>${esc(ep.ended_at ? new Date(ep.ended_at).toLocaleTimeString() : "")}</span>
          <button class="btn ghost sm act-copy-ep" data-epidx="${ep.episode_index}">복사</button>
        </div>
      </div>
      ${
        ep.user_content
          ? `
        <div class="ep-user-block">
          <div class="ep-role-label">사용자 요청</div>
          <div class="md-body">${renderMarkdownSafe(ep.user_content)}</div>
        </div>
      `
          : ""
      }
      ${
        hasExec
          ? `
        <div class="exec-fold-bar" data-sid="${esc(sessionId)}" data-start="${ep.start_turn_index}" data-end="${ep.end_turn_index}">
          <span>▸ 실행 내역 펼치기: 도구 ${ep.tool_step_count}회${toolBrief ? ` (${esc(toolBrief)})` : ""}${
              ep.thinking_chars ? ` · 추론 ${ep.thinking_chars.toLocaleString()}자` : ""
            }${ep.tool_errors.length ? ` · 오류 ${ep.tool_errors.length}건` : ""}</span>
          <span class="mono faint-txt">상세 스팬</span>
        </div>
        <div class="exec-spans-drawer hidden"></div>
      `
          : ""
      }
      ${
        ep.assistant_content || filesHtml
          ? `
        <div class="ep-asst-block">
          ${
            ep.assistant_content
              ? `<div class="md-body">${renderMarkdownSafe(
                  ep.assistant_content.length > 4200
                    ? ep.assistant_content.slice(0, 4200) + "\n\n*(이하 내용은 보관소 파일에 수록됨)*"
                    : ep.assistant_content
                )}</div>`
              : `<span class="sub-caption">(도구 실행 전용 단계)</span>`
          }
          ${filesHtml}
        </div>
      `
          : ""
      }
    </article>
  `;
}

function bindEpisodeInteractions(container, episodes, sessionId) {
  const epMap = new Map(episodes.map((e) => [Number(e.episode_index), e]));

  container.querySelectorAll(".act-copy-ep").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      const ep = epMap.get(Number(btn.dataset.epidx));
      if (!ep) return;
      const txt = `[사용자]\n${ep.user_content}\n\n[응답]\n${ep.assistant_content}`.trim();
      copyWithFeedback(e.currentTarget, txt);
    });
  });

  container.querySelectorAll(".exec-fold-bar").forEach((bar) => {
    bar.addEventListener("click", async () => {
      const drawer = bar.nextElementSibling;
      const willOpen = drawer.classList.contains("hidden");
      if (!willOpen) {
        drawer.classList.add("hidden");
        bar.firstElementChild.textContent = bar.firstElementChild.textContent.replace("▾ 실행 내역 접기", "▸ 실행 내역 펼치기");
        return;
      }
      drawer.classList.remove("hidden");
      bar.firstElementChild.textContent = bar.firstElementChild.textContent.replace("▸ 실행 내역 펼치기", "▾ 실행 내역 접기");
      if (drawer.dataset.loaded === "1") return;

      drawer.innerHTML = `<div class="sub-caption">스팬 불러오는 중...</div>`;
      try {
        const s = bar.dataset.start;
        const e = bar.dataset.end;
        const data = await apiJson(
          `/api/sessions/${encodeURIComponent(sessionId)}/spans?start=${s}&end=${e}`
        );
        const spans = (data.spans || []).filter((sp) => sp.role !== "user");
        drawer.dataset.loaded = "1";
        drawer.innerHTML = spans.length
          ? spans
              .map((sp) => {
                const isErr = sp.role === "tool_summary";
                const tools = (sp.tool_calls || [])
                  .map((tc) => (tc.target ? `${tc.name}(${tc.target})` : tc.name))
                  .join(", ");
                return `
                  <div class="nested-span ${sp.thinking ? "has-think" : ""} ${isErr ? "has-err" : ""}">
                    <div class="mono faint-txt" style="margin-bottom:3px;">
                      Turn #${sp.turn_index} · ${esc(sp.role)}${sp.line_no ? ` · line ${sp.line_no}` : ""}
                    </div>
                    ${
                      sp.thinking
                        ? `<details style="margin-bottom:4px;"><summary class="mono" style="cursor:pointer;color:var(--key);">추론 보기 (${sp.thinking.length.toLocaleString()}자)</summary><div class="code-block">${esc(sp.thinking)}</div></details>`
                        : ""
                    }
                    ${tools ? `<div class="mono" style="color:var(--soft);">${esc(tools)}</div>` : ""}
                    ${isErr ? `<div class="mono" style="color:var(--bad);">${esc(sp.content)}</div>` : ""}
                  </div>
                `;
              })
              .join("")
          : `<div class="sub-caption">세부 도구 기록 없음</div>`;
      } catch (err) {
        drawer.innerHTML = `<div class="sub-caption">스팬 조회 오류: ${esc(err.message)}</div>`;
      }
    });
  });

  const svg = container.querySelector(".sparkline-svg");
  if (svg) {
    svg.addEventListener("click", (e) => {
      const rect = svg.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const count = Number(svg.dataset.count || 1);
      const targetEp = Math.round(ratio * (count - 1));
      const el = document.getElementById(`ep-card-${targetEp}`);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  }
}

async function renderHandoffTab(sessionId, scrollEpisodeIdx = null) {
  const root = document.getElementById("session-detail");
  try {
    const [detail] = await Promise.all([
      apiJson(`/api/sessions/${encodeURIComponent(sessionId)}?episode_limit=90`),
      refreshHandoffComposer(sessionId),
    ]);
    if (state.currentSessionId !== sessionId) return;
    state.sessionDetail = detail;
    const s = detail.session;

    const decisionsHtml = detail.decisions.length
      ? detail.decisions
          .map(
            (d) => `
          <div class="decision-item ${d.status === "superseded" ? "superseded" : ""}" data-dbox="${d.id}">
            <div class="decision-top">
              <span>
                <code style="color:var(--key);">#${d.id} ${esc(d.category)}</code>
                ${d.inherited ? `<span class="meta-chip" style="margin:0 4px;">폴더공통</span>` : ""}
                ${esc(d.summary)}
                ${d.status === "superseded" ? `(→ #${d.superseded_by}로 대체됨)` : ""}
              </span>
              ${
                d.status === "active"
                  ? `<button class="btn ghost sm act-open-replace" data-did="${d.id}">대체</button>`
                  : ""
              }
            </div>
            <div class="inline-replace-row hidden" id="rep-row-${d.id}">
              <input type="text" placeholder="결정 #${d.id}을(를) 대체할 새 내용 입력..." />
              <button class="btn primary sm act-confirm-replace" data-did="${d.id}" data-cat="${esc(d.category)}">적용</button>
              <button class="btn ghost sm act-cancel-replace" data-did="${d.id}">취소</button>
            </div>
          </div>
        `
          )
          .join("")
      : `<div class="sub-caption" style="margin-top:6px;">등록된 결정·제약 기록이 없습니다. 작업 폴더 공통 규칙이나 설계 결정을 남겨 두면 후속 세션에 자동 포함됩니다.</div>`;

    const artifactsHtml = detail.artifacts.length
      ? detail.artifacts
          .map(
            (a, idx) => `
          <details class="artifact-acc">
            <summary>
              <span><code style="color:var(--key);">[${esc(a.kind)}]</code> ${esc(a.title)}</span>
              <span class="mono faint-txt">v${a.version} · ${(a.content.length / 1024).toFixed(1)} KB</span>
            </summary>
            <div style="display:flex;justify-content:flex-end;margin-top:6px;">
              <button class="btn ghost sm act-copy-art" data-aidx="${idx}">문서 복사</button>
            </div>
            <div class="code-block">${esc(a.content.slice(0, 18000))}</div>
          </details>
        `
          )
          .join("")
      : `<div class="sub-caption">연결된 계획·메모리·산출물 문서가 없습니다.</div>`;

    const epsNewestFirst = detail.episodes.slice().reverse();
    const episodesHtml = epsNewestFirst.length
      ? epsNewestFirst.map((ep) => renderEpisodeCardHtml(ep, sessionId)).join("")
      : `<div class="empty-state">저장된 대화 에피소드가 없습니다.</div>`;

    root.innerHTML = `
      <div class="surface-card">
        <div class="card-head">
          <div>
            <h2 class="card-title">${esc(s.title)}</h2>
            <div class="meta-strip">
              <span class="meta-chip">${esc(s.session_id)}</span>
              <span class="meta-chip">모델: ${esc(s.model || "N/A")}</span>
              <span class="meta-chip">대화 ${s.episode_count || 0}회 · 도구 ${s.tool_step_count || 0}회</span>
              ${s.cwd ? `<span class="meta-chip">폴더: ${esc(s.cwd)}</span>` : ""}
              ${
                hasDesktopApi() && s.cwd
                  ? `<button id="btn-open-cwd" class="btn ghost sm">탐색기</button>`
                  : ""
              }
            </div>
          </div>
          <div class="row-gap">
            <button id="btn-open-composer-inline" class="btn primary sm">이어받기 패킷</button>
            <button id="btn-go-audit" class="btn ghost sm">세션 진단 →</button>
          </div>
        </div>
        ${renderContextSparklineSvg(detail.context_curve)}
      </div>

      <div class="surface-card">
        <div class="section-title">
          <span>결정 및 제약 기록 (${detail.decisions.filter((d) => d.status === "active").length}건 활성)</span>
        </div>
        <div class="decision-form">
          <select id="cp-cat">
            <option value="constraint">제약조건</option>
            <option value="decision">설계결정</option>
            <option value="next_action">다음 작업</option>
          </select>
          <input id="cp-text" type="text" placeholder="계정·모델 전환 시 유지할 제약이나 설계 결정을 입력..." />
          <label class="toggle-label" title="같은 작업 폴더(cwd)의 다른 세션에도 자동 승계">
            <input type="checkbox" id="cp-share-cwd" ${s.cwd ? "checked" : ""} />
            <span>폴더 공유</span>
          </label>
          <button id="btn-add-cp" class="btn primary">추가</button>
        </div>
        ${decisionsHtml}
      </div>

      <details class="surface-card" ${detail.artifacts.length <= 3 && detail.artifacts.length > 0 ? "open" : ""}>
        <summary class="section-title" style="cursor:pointer;margin:0;">
          <span>참조 문서 · 계획 · 메모리 (${detail.artifacts.length}건)</span>
        </summary>
        <div style="margin-top:9px;">${artifactsHtml}</div>
      </details>

      <div>
        <div class="section-title" style="padding:0 4px;">
          <span>대화 에피소드 (최신순 · 총 ${detail.episodes.length}회)</span>
        </div>
        <div class="episode-list">${episodesHtml}</div>
      </div>
    `;

    const cwdBtn = document.getElementById("btn-open-cwd");
    if (cwdBtn) {
      cwdBtn.addEventListener("click", () => window.pywebview.api.open_in_explorer("custom", s.cwd));
    }
    document.getElementById("btn-open-composer-inline").addEventListener("click", () => {
      const shell = document.getElementById("app-shell");
      shell.classList.remove("composer-collapsed");
      localStorage.setItem("acb_composer_collapsed", "0");
    });
    document.getElementById("btn-go-audit").addEventListener("click", () => switchTab("audit"));

    const submitNewDecision = async () => {
      const inp = document.getElementById("cp-text");
      const summary = inp.value.trim();
      if (!summary) return;
      const shareCwd = document.getElementById("cp-share-cwd").checked ? s.cwd || "" : "";
      await apiJson("/api/decisions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionId,
          category: document.getElementById("cp-cat").value,
          summary,
          project_cwd: shareCwd,
        }),
      });
      inp.value = "";
      renderHandoffTab(sessionId);
    };
    document.getElementById("btn-add-cp").addEventListener("click", submitNewDecision);
    document.getElementById("cp-text").addEventListener("keydown", (e) => {
      if (e.key === "Enter") submitNewDecision();
    });

    root.querySelectorAll(".act-open-replace").forEach((btn) => {
      btn.addEventListener("click", () => {
        const row = document.getElementById(`rep-row-${btn.dataset.did}`);
        row.classList.remove("hidden");
        row.querySelector("input").focus();
      });
    });
    root.querySelectorAll(".act-cancel-replace").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.getElementById(`rep-row-${btn.dataset.did}`).classList.add("hidden");
      });
    });
    root.querySelectorAll(".act-confirm-replace").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const oldId = Number(btn.dataset.did);
        const row = document.getElementById(`rep-row-${oldId}`);
        const val = row.querySelector("input").value.trim();
        if (!val) return;
        await apiJson("/api/decisions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_id: sessionId,
            category: btn.dataset.cat || "decision",
            summary: val,
            project_cwd: s.cwd || "",
            supersedes_id: oldId,
          }),
        });
        renderHandoffTab(sessionId);
      });
    });

    root.querySelectorAll(".act-copy-art").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        const art = detail.artifacts[Number(btn.dataset.aidx)];
        if (art) copyWithFeedback(e.currentTarget, art.content);
      });
    });

    bindEpisodeInteractions(root, detail.episodes, sessionId);

    if (scrollEpisodeIdx !== null && scrollEpisodeIdx >= 0) {
      const targetEl = document.getElementById(`ep-card-${scrollEpisodeIdx}`);
      if (targetEl) targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  } catch (err) {
    root.innerHTML = `<div class="surface-card">세션 조회 오류: ${esc(err.message)}</div>`;
  }
}

/* Tab 2: Session Diagnostics */
async function renderAuditTab(sessionId) {
  const root = document.getElementById("audit-detail");
  try {
    const rep = await apiJson(`/api/audit/${encodeURIComponent(sessionId)}`);
    if (state.currentSessionId !== sessionId) return;
    state.auditReport = rep;
    drawAuditDom();
  } catch (err) {
    root.innerHTML = `<div class="surface-card">진단 조회 오류: ${esc(err.message)}</div>`;
  }
}

function drawAuditDom() {
  const rep = state.auditReport;
  if (!rep) return;
  const root = document.getElementById("audit-detail");
  const m = rep.metrics;
  const s = rep.session;

  const findingsHtml = rep.findings
    .map(
      (f) => `
      <div class="finding-item sev-${esc(f.severity)}">
        <div class="finding-bar"></div>
        <div>
          <div style="font-weight:600;font-size:12.5px;">${esc(f.title)}</div>
          <div style="font-size:12px;color:var(--soft);margin-top:2px;">${esc(f.detail)}</div>
        </div>
      </div>
    `
    )
    .join("");

  const maxPre = Math.max(...rep.compactions.map((c) => c.pre_tokens || 1), 1);
  const waterfallHtml = rep.compactions.length
    ? rep.compactions
        .map((c) => {
          const prePct = Math.min(100, Math.round((c.pre_tokens / maxPre) * 100));
          const survivePct = c.pre_tokens > 0 ? Math.round((c.post_tokens / c.pre_tokens) * 100) : 0;
          const dropPct = 100 - survivePct;
          const tsStr = c.timestamp ? new Date(c.timestamp).toLocaleString() : "-";
          const gapHtml =
            c.gap_minutes !== null
              ? c.gap_minutes <= 25
                ? `<span class="cmp-badge">${c.gap_minutes}분 간격</span>`
                : `<span>${c.gap_minutes}분 간격</span>`
              : `<span>첫 압축</span>`;
          return `
            <div class="waterfall-row">
              <span>${esc(tsStr)}</span>
              <div style="width:${prePct}%;min-width:110px;">
                <div class="wf-track" title="${c.pre_tokens.toLocaleString()} → ${c.post_tokens.toLocaleString()} (-${dropPct}%)">
                  <div class="wf-survive" style="width:${survivePct}%;"></div>
                </div>
              </div>
              <span style="text-align:right;">
                ${(c.pre_tokens / 1000).toFixed(0)}k → ${(c.post_tokens / 1000).toFixed(0)}k (-${dropPct}%) ${gapHtml}
              </span>
            </div>
          `;
        })
        .join("")
    : `<div class="sub-caption">컨텍스트 자동 압축 기록이 없습니다.</div>`;

  const filteredEps = (rep.episodes || [])
    .slice()
    .reverse()
    .filter((ep) => {
      if (state.auditFilter === "thinking" && !ep.thinking_chars) return false;
      if (state.auditFilter === "edited" && !(ep.files_touched && ep.files_touched.length)) return false;
      if (state.auditFilter === "errors" && !(ep.tool_errors && ep.tool_errors.length)) return false;
      if (state.auditTextFilter) {
        const q = state.auditTextFilter.toLowerCase();
        const blob = `${ep.user_content} ${ep.assistant_content} ${ep.thinking_preview} ${(
          ep.files_touched || []
        ).join(" ")}`.toLowerCase();
        if (!blob.includes(q)) return false;
      }
      return true;
    });

  root.innerHTML = `
    <div class="surface-card">
      <div class="card-head">
        <div>
          <h2 class="card-title">세션 진단: ${esc(s.title)}</h2>
          <div class="meta-strip">
            <span class="meta-chip">${esc(rep.raw_file)}</span>
            ${rep.raw_size_bytes ? `<span class="meta-chip">${(rep.raw_size_bytes / (1024 * 1024)).toFixed(2)} MB</span>` : ""}
          </div>
        </div>
        <button id="btn-rerun-audit" class="btn ghost sm">새로고침</button>
      </div>

      <div class="kpi-strip">
        <div class="kpi-cell">
          <div class="kpi-label">대화 / 도구 스텝</div>
          <div class="kpi-val">${m.episode_count} / ${m.tool_step_count}</div>
          <div class="kpi-sub">원시 레코드 ${s.turn_count}건</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-label">컨텍스트 압축</div>
          <div class="kpi-val">${m.compaction_count}</div>
          <div class="kpi-sub">25분 내 연속: ${m.rapid_compaction_count}회</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-label">누적 축소 토큰</div>
          <div class="kpi-val">${m.cumulative_dropped_tokens.toLocaleString()}</div>
          <div class="kpi-sub">최대 점유: ${m.peak_context_tokens.toLocaleString()}</div>
        </div>
        <div class="kpi-cell">
          <div class="kpi-label">대용량 출력 / 편집</div>
          <div class="kpi-val">${m.large_output_count} / ${m.file_write_count}</div>
          <div class="kpi-sub">웹 검색 ${m.web_search_count}회 · 한도 ${m.rate_limit_count}회</div>
        </div>
      </div>
      ${renderContextSparklineSvg(rep.context_curve, rep.compactions)}
    </div>

    <div class="surface-card">
      <div class="section-title"><span>진단 결과</span></div>
      ${findingsHtml}
      ${
        rep.corrective_prompt
          ? `
        <div style="margin-top:9px;">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="sub-caption">컨텍스트 운용 권고문</span>
            <button id="btn-copy-presc" class="btn ghost sm">권고문 복사</button>
          </div>
          <div class="code-block">${esc(rep.corrective_prompt)}</div>
        </div>
      `
          : ""
      }
    </div>

    <div class="surface-card">
      <div class="section-title"><span>압축 전후 토큰 추이 (포인트색: 유지 · 붉은색: 요약 대체)</span></div>
      ${waterfallHtml}
    </div>

    <div>
      <div class="card-head" style="margin-bottom:8px;">
        <div class="source-pills" id="audit-ep-pills">
          ${[
            ["all", "전체 에피소드"],
            ["thinking", "추론 포함"],
            ["edited", "파일 수정"],
            ["errors", "오류 발생"],
          ]
            .map(
              ([val, label]) =>
                `<button class="src-chip ${state.auditFilter === val ? "active" : ""}" data-af="${val}">${label}</button>`
            )
            .join("")}
        </div>
        <input id="audit-filter-q" type="text" value="${esc(state.auditTextFilter)}" placeholder="에피소드·파일 필터..." style="width:220px;" />
      </div>
      <div class="episode-list">
        ${
          filteredEps.length
            ? filteredEps.map((ep) => renderEpisodeCardHtml(ep, s.session_id)).join("")
            : `<div class="empty-state">해당 조건의 에피소드가 없습니다.</div>`
        }
      </div>
    </div>
  `;

  document.getElementById("btn-rerun-audit").addEventListener("click", () =>
    renderAuditTab(s.session_id)
  );
  const prescBtn = document.getElementById("btn-copy-presc");
  if (prescBtn) {
    prescBtn.addEventListener("click", (e) =>
      copyWithFeedback(e.currentTarget, rep.corrective_prompt)
    );
  }
  root.querySelectorAll("#audit-ep-pills .src-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.auditFilter = chip.dataset.af;
      drawAuditDom();
    });
  });
  const afInput = document.getElementById("audit-filter-q");
  afInput.addEventListener("input", (e) => {
    state.auditTextFilter = e.target.value;
    const pos = e.target.selectionStart;
    drawAuditDom();
    const nextInput = document.getElementById("audit-filter-q");
    nextInput.focus();
    nextInput.setSelectionRange(pos, pos);
  });

  bindEpisodeInteractions(root, rep.episodes || [], s.session_id);
}

/* Tab 3: 4-Way RRF Hybrid Semantic Search & Evidence Basket */
function updateBasketBar() {
  const bar = document.getElementById("search-basket-bar");
  const cnt = state.basketKeys.size;
  if (cnt === 0) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  document.getElementById("basket-count").textContent = `${cnt}건 선택됨`;
}

async function runVaultSearch() {
  const q = document.getElementById("vault-search-input").value.trim();
  const resEl = document.getElementById("search-results");
  const metaEl = document.getElementById("search-query-meta");
  if (!q) {
    resEl.innerHTML = "";
    metaEl.classList.add("hidden");
    return;
  }

  const qs = new URLSearchParams({ q, limit: "20" });
  const kind = document.getElementById("search-kind-filter").value;
  if (kind) qs.set("kind", kind);
  if (document.getElementById("search-current-only").checked && state.currentSessionId) {
    qs.set("session_id", state.currentSessionId);
  } else if (document.getElementById("search-cwd-only").checked) {
    const curSess = state.sessions.find((s) => s.session_id === state.currentSessionId);
    if (curSess && curSess.cwd) qs.set("cwd", curSess.cwd);
  }

  try {
    const data = await apiJson(`/api/search?${qs.toString()}`);
    state.searchMatches = data.matches || [];
    const p = data.parsed || {};
    const metaBadges = [];
    if (p.stems && p.stems.length) metaBadges.push(`어간 분석: ${p.stems.join(", ")}`);
    if (p.concepts && p.concepts.length) metaBadges.push(`개념 확장: ${p.concepts.join(", ")}`);
    if (p.direct_range) metaBadges.push(`범위 조회: ${p.direct_range}`);
    metaBadges.push(`검색 결과 ${state.searchMatches.length}건`);
    metaEl.innerHTML = metaBadges.map((b) => `<span class="meta-chip">${esc(b)}</span>`).join("");
    metaEl.classList.remove("hidden");

    if (!state.searchMatches.length) {
      resEl.innerHTML = `<div class="surface-card empty-state">일치하는 대화·문서·결정이 없습니다.</div>`;
      return;
    }

    resEl.innerHTML = state.searchMatches
      .map((m, idx) => {
        const checked = state.basketKeys.has(m.doc_key) ? "checked" : "";
        const kindLabel =
          m.doc_kind === "artifact"
            ? "문서"
            : m.doc_kind === "decision"
            ? "결정"
            : m.episode_index >= 0
            ? `대화 #ep${m.episode_index}`
            : `턴 #${m.turn_index}`;
        const simLabel =
          m.semantic_similarity > 0 ? ` · 유사도 ${m.semantic_similarity}` : "";
        return `
          <article class="search-hit-card">
            <div class="hit-top">
              <div class="row-gap">
                <input type="checkbox" class="act-basket-chk" data-dkey="${esc(m.doc_key)}" ${checked} title="묶음 복사에 추가" />
                <span class="meta-chip" style="color:var(--key);">${esc(kindLabel)}</span>
                <strong>${esc(m.session_title)}</strong>
                <span class="faint-txt mono">(${esc(m.session_source)})</span>
              </div>
              <div class="row-gap">
                <div class="hit-channels">
                  ${(m.match_channels || [])
                    .map((ch) => `<span class="ch-pill">${esc(ch)}</span>`)
                    .join("")}
                </div>
                <span class="mono faint-txt">RRF ${m.score}${esc(simLabel)}</span>
              </div>
            </div>
            <div class="hit-snippet">${m.snippet_html || esc(m.content.slice(0, 260))}</div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
              <div class="file-chip-row" style="margin:0;">
                ${(m.files_touched || [])
                  .slice(0, 4)
                  .map((f) => `<span class="file-chip">${esc(f.split(/[\\/]/).pop() || f)}</span>`)
                  .join("")}
              </div>
              <div class="row-gap">
                <button class="btn ghost sm act-jump-hit" data-hidx="${idx}">세션에서 열기</button>
                <button class="btn ghost sm act-copy-hit" data-hidx="${idx}">복사</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    resEl.querySelectorAll(".act-basket-chk").forEach((chk) => {
      chk.addEventListener("change", () => {
        if (chk.checked) state.basketKeys.add(chk.dataset.dkey);
        else state.basketKeys.delete(chk.dataset.dkey);
        updateBasketBar();
      });
    });

    resEl.querySelectorAll(".act-jump-hit").forEach((btn) => {
      btn.addEventListener("click", () => {
        const m = state.searchMatches[Number(btn.dataset.hidx)];
        if (m) selectSession(m.session_id, m.episode_index >= 0 ? m.episode_index : null);
      });
    });

    resEl.querySelectorAll(".act-copy-hit").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        const m = state.searchMatches[Number(btn.dataset.hidx)];
        if (m) {
          copyWithFeedback(
            e.currentTarget,
            `## [${m.session_title}] ${m.title}\n${m.content}`
          );
        }
      });
    });
  } catch (err) {
    showToast(`검색 오류: ${err.message}`);
  }
}

document.getElementById("btn-clear-basket").addEventListener("click", () => {
  state.basketKeys.clear();
  document.querySelectorAll(".act-basket-chk").forEach((c) => (c.checked = false));
  updateBasketBar();
});

document.getElementById("btn-copy-basket").addEventListener("click", (e) => {
  const chosen = state.searchMatches.filter((m) => state.basketKeys.has(m.doc_key));
  if (!chosen.length) return;
  const md = [
    `# [선택한 과거 기록 묶음 (${chosen.length}건)]`,
    "",
    ...chosen.map(
      (m) =>
        `## ${m.session_title} (${m.doc_kind} ${m.episode_index >= 0 ? `#ep${m.episode_index}` : ""})\n${m.content.slice(0, 4000)}\n`
    ),
  ].join("\n");
  copyWithFeedback(e.currentTarget, md, `${chosen.length}건의 기록이 묶음 복사되었습니다.`);
});

/* Tab 4: Settings */
async function renderSettingsTab() {
  const root = document.getElementById("settings-detail");
  const health = await apiJson("/api/health");
  state.health = health;
  const cfg = health.settings || {};
  if (hasDesktopApi()) {
    state.desktop = await window.pywebview.api.get_desktop_state();
  }
  const mcpJson = JSON.stringify(health.mcp_config || {}, null, 2);
  const dbMb = ((health.db_size_bytes || 0) / (1024 * 1024)).toFixed(2);
  const autostart = hasDesktopApi() ? state.desktop.autostart_enabled : health.autostart_enabled;

  root.innerHTML = `
    <div class="surface-card">
      <div class="section-title"><span>외관 및 색조 (Laplace 호환 토큰)</span></div>
      <div class="setting-item">
        <div>
          <strong>화면 모드</strong>
          <div class="sub-caption">한지 라이트 모드와 흑요석 다크 모드 전환</div>
        </div>
        <div class="row-gap">
          <button class="btn ghost sm ${state.look === "light" ? "active" : ""}" data-setlook="light">라이트</button>
          <button class="btn ghost sm ${state.look === "dark" ? "active" : ""}" data-setlook="dark">다크</button>
        </div>
      </div>
      <div class="setting-item">
        <div>
          <strong>포인트 색조 (OKLCH Hue)</strong>
          <div class="sub-caption">눈의 피로가 적은 지각 균일 색조 선택</div>
        </div>
        <div class="hue-swatches">
          ${HUE_PRESETS.map(
            (p) =>
              `<button class="hue-dot ${state.hue === p.hue ? "active" : ""}" data-hue="${p.hue}" title="${p.name} (${p.hue})" style="background:oklch(0.65 0.11 ${p.hue});"></button>`
          ).join("")}
        </div>
      </div>
    </div>

    <div class="surface-card">
      <div class="section-title"><span>의미 검색 임베딩 엔진</span></div>
      <div class="setting-item">
        <div>
          <strong>벡터 임베딩 제공자</strong>
          <div class="sub-caption">기본 내장 벡터는 오프라인에서 즉시 작동하며, 외부 신경망 임베딩으로 확장할 수 있습니다.</div>
        </div>
        <select id="cfg-embed-provider">
          <option value="local" ${cfg.embed_provider === "local" ? "selected" : ""}>내장 서브워드·개념 벡터 (오프라인 256d)</option>
          <option value="ollama" ${cfg.embed_provider === "ollama" ? "selected" : ""}>로컬 Ollama (bge-m3 등)</option>
          <option value="gemini" ${cfg.embed_provider === "gemini" ? "selected" : ""}>Gemini Embedding API</option>
        </select>
      </div>
      <div class="setting-item ${cfg.embed_provider === "ollama" ? "" : "hidden"}" id="row-ollama">
        <div style="flex:1;">
          <strong>Ollama 주소 및 모델명</strong>
          <div class="row-gap" style="margin-top:5px;">
            <input id="cfg-ollama-url" type="text" value="${esc(cfg.ollama_url || "http://127.0.0.1:11434")}" style="flex:1;" />
            <input id="cfg-ollama-model" type="text" value="${esc(cfg.ollama_model || "bge-m3")}" style="width:130px;" />
          </div>
        </div>
      </div>
      <div class="setting-item ${cfg.embed_provider === "gemini" ? "" : "hidden"}" id="row-gemini">
        <div style="flex:1;">
          <strong>Gemini API 키 (로컬 <code>data/config.json</code>에만 저장)</strong>
          <div class="row-gap" style="margin-top:5px;">
            <input id="cfg-gemini-key" type="password" placeholder="${cfg.has_gemini_api_key ? "저장된 키 유지됨 (변경 시에만 입력)" : "AIza..."}" style="flex:1;" />
          </div>
        </div>
      </div>
      <div class="setting-item">
        <div>
          <strong>검색 색인 및 벡터 재구축</strong>
          <div class="sub-caption">전체 에피소드·문서·결정 색인을 다시 계산합니다</div>
        </div>
        <div class="row-gap">
          <button id="btn-save-embed" class="btn primary sm">설정 저장</button>
          <button id="btn-reindex" class="btn ghost sm">색인 재구축</button>
        </div>
      </div>
    </div>

    <div class="surface-card">
      <div class="section-title"><span>데스크톱 런타임 및 로컬 보안</span></div>
      <div class="setting-item">
        <div>
          <strong>로컬 서버 주소</strong>
          <div class="sub-caption mono">${esc(location.origin)}</div>
        </div>
        ${hasDesktopApi() ? `<button id="btn-ext-browser" class="btn ghost sm">브라우저로 열기</button>` : ""}
      </div>
      <div class="setting-item">
        <div>
          <strong>SQLite 보관소 경로</strong>
          <div class="sub-caption mono">${esc(health.db_path)} (${dbMb} MB)</div>
        </div>
        ${hasDesktopApi() ? `<button id="btn-open-data" class="btn ghost sm">데이터 폴더</button>` : ""}
      </div>
      <div class="setting-item">
        <div>
          <strong>로컬 프로세스·확장 토큰 인증</strong>
          <div class="sub-caption">승인되지 않은 타 크롬 확장 및 외부 프로세스의 API 접근 차단</div>
        </div>
        <div class="row-gap">
          ${hasDesktopApi() ? `<button id="btn-copy-token" class="btn ghost sm">토큰 복사</button>` : ""}
          <input type="checkbox" id="chk-req-token" ${cfg.require_local_token !== false ? "checked" : ""} />
        </div>
      </div>
      ${
        hasDesktopApi()
          ? `
        <div class="setting-item">
          <div>
            <strong>창을 닫아도 백그라운드 데몬 유지</strong>
            <div class="sub-caption">창 종료 후에도 브라우저 확장과 MCP 조회를 상시 지원</div>
          </div>
          <input type="checkbox" id="chk-keep" ${state.desktop.keep_daemon_on_close ? "checked" : ""} />
        </div>
        <div class="setting-item">
          <div>
            <strong>Windows 로그인 시 자동 시작</strong>
            <div class="sub-caption">부팅 시 백그라운드 데몬 자동 구동</div>
          </div>
          <input type="checkbox" id="chk-auto" ${autostart ? "checked" : ""} />
        </div>
        <div class="setting-item">
          <div>
            <strong>앱 및 백그라운드 데몬 종료</strong>
            <div class="sub-caption">실행 중인 상주 데몬 프로세스까지 함께 중지</div>
          </div>
          <button id="btn-quit-all" class="btn danger sm">데몬 포함 종료</button>
        </div>
      `
          : ""
      }
    </div>

    <div class="surface-card">
      <div class="section-title"><span>브라우저 확장 &amp; MCP 서버 (Tools · Resources · Prompts)</span></div>
      <div class="setting-item">
        <div>
          <strong>Chrome / Edge / Brave 확장 폴더</strong>
          <div class="sub-caption mono">${esc(health.extension_path || "")}</div>
        </div>
        ${hasDesktopApi() ? `<button id="btn-open-ext" class="btn primary sm">확장 폴더 열기</button>` : ""}
      </div>
      <div style="margin-top:10px;">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="sub-caption">MCP 클라이언트 등록 설정 (<code>continuity://latest/handoff</code> 리소스 지원)</span>
          <button id="btn-copy-mcp" class="btn ghost sm">JSON 복사</button>
        </div>
        <div class="code-block">${esc(mcpJson)}</div>
      </div>
    </div>
  `;

  root.querySelectorAll("[data-setlook]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      applyTheme(btn.dataset.setlook, state.hue, e);
      await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ look: state.look }),
      });
      renderSettingsTab();
    });
  });

  root.querySelectorAll("[data-hue]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      applyTheme(state.look, Number(btn.dataset.hue));
      await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hue: state.hue }),
      });
      renderSettingsTab();
    });
  });

  const provSel = document.getElementById("cfg-embed-provider");
  provSel.addEventListener("change", () => {
    document.getElementById("row-ollama").classList.toggle("hidden", provSel.value !== "ollama");
    document.getElementById("row-gemini").classList.toggle("hidden", provSel.value !== "gemini");
  });

  document.getElementById("btn-save-embed").addEventListener("click", async () => {
    const keyVal = document.getElementById("cfg-gemini-key").value.trim();
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        embed_provider: provSel.value,
        ollama_url: document.getElementById("cfg-ollama-url").value.trim(),
        ollama_model: document.getElementById("cfg-ollama-model").value.trim(),
        gemini_api_key: keyVal || "__KEEP__",
      }),
    });
    showToast("임베딩 설정이 저장되었습니다.");
    renderSettingsTab();
  });

  document.getElementById("btn-reindex").addEventListener("click", async () => {
    await apiJson("/api/reindex", { method: "POST" });
    showToast("백그라운드 색인 재구축을 시작했습니다.");
  });

  document.getElementById("chk-req-token").addEventListener("change", async (e) => {
    await apiJson("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ require_local_token: e.target.checked }),
    });
    showToast(e.target.checked ? "로컬 토큰 인증 활성화됨" : "로컬 토큰 인증 해제됨");
  });

  document.getElementById("btn-copy-mcp").addEventListener("click", (e) =>
    copyWithFeedback(e.currentTarget, mcpJson)
  );

  if (hasDesktopApi()) {
    const tokBtn = document.getElementById("btn-copy-token");
    if (tokBtn) {
      tokBtn.addEventListener("click", async (e) => {
        const r = await window.pywebview.api.copy_local_token();
        if (r && r.ok) copyWithFeedback(e.currentTarget, r.token, "로컬 인증 토큰 복사됨");
      });
    }
    document.getElementById("btn-ext-browser").addEventListener("click", () =>
      window.pywebview.api.open_external_url(location.origin)
    );
    document.getElementById("btn-open-data").addEventListener("click", () =>
      window.pywebview.api.open_in_explorer("data", "")
    );
    document.getElementById("btn-open-ext").addEventListener("click", () =>
      window.pywebview.api.open_in_explorer("extension", "")
    );
    document.getElementById("chk-keep").addEventListener("change", async (e) => {
      await window.pywebview.api.set_keep_daemon_on_close(e.target.checked);
      showToast(e.target.checked ? "백그라운드 데몬 유지 켜짐" : "창 종료 시 함께 종료됨");
    });
    document.getElementById("chk-auto").addEventListener("change", async (e) => {
      const r = await window.pywebview.api.set_windows_autostart(e.target.checked);
      showToast(r.autostart_enabled ? "Windows 자동 시작 등록됨" : "자동 시작 해제됨");
    });
    document.getElementById("btn-quit-all").addEventListener("click", () =>
      window.pywebview.api.quit_app_and_stop_daemon()
    );
  }
}

/* Command Palette (Ctrl+K) & Keyboard Shortcuts */
function openCmdk() {
  const bd = document.getElementById("cmdk-backdrop");
  const inp = document.getElementById("cmdk-input");
  bd.classList.remove("hidden");
  inp.value = "";
  renderCmdkList("");
  inp.focus();
}

function closeCmdk() {
  document.getElementById("cmdk-backdrop").classList.add("hidden");
}

function renderCmdkList(q) {
  const ql = q.trim().toLowerCase();
  const actions = [
    { label: "탭 전환: 대화 · 이어받기", hint: "Alt+1", run: () => switchTab("handoff") },
    { label: "탭 전환: 세션 진단", hint: "Alt+2", run: () => switchTab("audit") },
    { label: "탭 전환: 의미 검색", hint: "Alt+3", run: () => switchTab("search") },
    { label: "탭 전환: 환경 설정", hint: "Alt+4", run: () => switchTab("settings") },
    {
      label: `화면 테마 전환 (${state.look === "dark" ? "라이트 모드로" : "다크 모드로"})`,
      hint: "Theme",
      run: () => document.getElementById("btn-theme").click(),
    },
  ];
  if (q.trim()) {
    actions.unshift({
      label: `의미 검색 실행: "${q.trim()}"`,
      hint: "Enter",
      run: () => {
        switchTab("search");
        document.getElementById("vault-search-input").value = q.trim();
        runVaultSearch();
      },
    });
  }
  const sessItems = state.sessions
    .filter(
      (s) =>
        !ql ||
        (s.title || "").toLowerCase().includes(ql) ||
        s.session_id.toLowerCase().includes(ql) ||
        (s.cwd || "").toLowerCase().includes(ql)
    )
    .slice(0, 14)
    .map((s) => ({
      label: `[${s.source}] ${s.title}`,
      hint: `대화 ${s.episode_count || 0}회`,
      run: () => selectSession(s.session_id),
    }));

  state.cmdkItems = [
    ...actions.filter((a) => !ql || a.label.toLowerCase().includes(ql) || a.hint === "Enter"),
    ...sessItems,
  ];
  state.cmdkIndex = 0;
  drawCmdkSelection();
}

function drawCmdkSelection() {
  const list = document.getElementById("cmdk-list");
  list.innerHTML = state.cmdkItems
    .map(
      (it, i) => `
      <div class="cmdk-item ${i === state.cmdkIndex ? "selected" : ""}" data-cidx="${i}">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.label)}</span>
        <span class="mono faint-txt">${esc(it.hint)}</span>
      </div>
    `
    )
    .join("");
  list.querySelectorAll(".cmdk-item").forEach((el) => {
    el.addEventListener("click", () => {
      const item = state.cmdkItems[Number(el.dataset.cidx)];
      closeCmdk();
      if (item) item.run();
    });
  });
}

document.getElementById("btn-cmdk").addEventListener("click", openCmdk);
document.getElementById("cmdk-backdrop").addEventListener("click", (e) => {
  if (e.target.id === "cmdk-backdrop") closeCmdk();
});
document.getElementById("cmdk-input").addEventListener("input", (e) => renderCmdkList(e.target.value));
document.getElementById("cmdk-input").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") {
    e.preventDefault();
    state.cmdkIndex = Math.min(state.cmdkItems.length - 1, state.cmdkIndex + 1);
    drawCmdkSelection();
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    state.cmdkIndex = Math.max(0, state.cmdkIndex - 1);
    drawCmdkSelection();
  } else if (e.key === "Enter") {
    e.preventDefault();
    const item = state.cmdkItems[state.cmdkIndex];
    closeCmdk();
    if (item) item.run();
  } else if (e.key === "Escape") {
    closeCmdk();
  }
});

window.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    openCmdk();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
    e.preventDefault();
    document.getElementById("btn-toggle-sidebar").click();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "j") {
    e.preventDefault();
    document.getElementById("btn-toggle-composer").click();
    return;
  }
  if (e.altKey && ["1", "2", "3", "4"].includes(e.key)) {
    e.preventDefault();
    switchTab(["handoff", "audit", "search", "settings"][Number(e.key) - 1]);
    return;
  }
  const tag = (document.activeElement?.tagName || "").toLowerCase();
  const inInput = tag === "input" || tag === "textarea" || tag === "select";
  if (!inInput && e.key === "/") {
    e.preventDefault();
    document.getElementById("session-title-filter").focus();
    return;
  }
  if (
    (!inInput || document.activeElement?.id === "session-title-filter") &&
    (e.key === "ArrowDown" || e.key === "ArrowUp")
  ) {
    if (!state.filteredSessions.length) return;
    e.preventDefault();
    const idx = state.filteredSessions.findIndex((s) => s.session_id === state.currentSessionId);
    const next =
      e.key === "ArrowDown"
        ? Math.min(state.filteredSessions.length - 1, idx + 1)
        : Math.max(0, idx - 1);
    selectSession(state.filteredSessions[next].session_id);
  }
});

document.getElementById("btn-sync").addEventListener("click", async () => {
  await apiJson("/api/sync", { method: "POST" });
  showToast("로컬 세션 증분 동기화됨");
  await loadSessions(true);
});

document.getElementById("session-title-filter").addEventListener("input", renderSessionList);
document.getElementById("btn-search").addEventListener("click", runVaultSearch);
document.getElementById("vault-search-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runVaultSearch();
});

window.addEventListener("pywebviewready", async () => {
  state.desktop = await window.pywebview.api.get_desktop_state();
  document.getElementById("mode-badge").textContent = "DESKTOP 3.0";
  window.pywebview.api.set_window_theme(state.look === "dark");
});

loadSessions();
connectEventStream();
