"use strict";

(() => {
  if (window.__ACB_CONTENT_LOADED__) return;
  window.__ACB_CONTENT_LOADED__ = true;

  const HOST = location.hostname;
  const IS_CLAUDE = HOST.includes("claude.ai");
  const IS_GEMINI = HOST.includes("gemini.google.com");
  const IS_CHATGPT = HOST.includes("chatgpt.com");
  const SOURCE_NAME = IS_CLAUDE
    ? "claude-web"
    : IS_GEMINI
    ? "gemini-web"
    : "chatgpt-web";

  let lastPayloadHash = "";
  let lastSyncRunAt = 0;
  let syncTimer = null;
  let lastHandledLookup = "";
  let currentBoundOriginSessionId = null;

  function simpleHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16);
  }

  function detectSessionId() {
    const path = location.pathname;
    if (IS_CLAUDE) {
      const m = path.match(/\/chat\/([a-zA-Z0-9-]+)/);
      return m ? `claude-web:${m[1]}` : null;
    }
    if (IS_GEMINI) {
      const m = path.match(/\/app\/([a-zA-Z0-9_-]+)/);
      return m ? `gemini-web:${m[1]}` : null;
    }
    if (IS_CHATGPT) {
      const m = path.match(/\/c\/([a-zA-Z0-9-]+)/);
      return m ? `chatgpt-web:${m[1]}` : null;
    }
    return null;
  }

  function detectAccountHint() {
    if (IS_GEMINI) {
      const uMatch = location.pathname.match(/\/u\/(\d+)\//);
      const slot = uMatch ? `u/${uMatch[1]}` : "u/0";
      const acctBtn = document.querySelector('a[aria-label*="Google"][href*="SignOutOptions"]');
      const aria = acctBtn ? acctBtn.getAttribute("aria-label") || "" : "";
      const emailMatch = aria.match(/([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})/);
      return emailMatch ? `${slot}:${emailMatch[1]}` : slot;
    }
    if (IS_CLAUDE) {
      const userMenu = document.querySelector('[data-testid="user-menu-button"]');
      const label = userMenu ? (userMenu.textContent || "").trim().slice(0, 32) : "";
      return label || "claude-session";
    }
    return "web";
  }

  function domNodeToMarkdown(el) {
    if (!el) return "";
    const clone = el.cloneNode(true);
    clone.querySelectorAll("button, svg, style, script, .sr-only").forEach((n) => n.remove());

    clone.querySelectorAll("pre").forEach((pre) => {
      const codeEl = pre.querySelector("code");
      let lang = "";
      if (codeEl && codeEl.className) {
        const m = codeEl.className.match(/language-([a-zA-Z0-9_+-]+)/);
        if (m) lang = m[1];
      }
      const codeText = (codeEl || pre).textContent || "";
      const fenced = `\n\`\`\`${lang}\n${codeText.replace(/\n+$/, "")}\n\`\`\`\n`;
      pre.replaceWith(document.createTextNode(fenced));
    });

    clone.querySelectorAll("code").forEach((c) => {
      const txt = c.textContent || "";
      if (!txt.includes("\n")) {
        c.replaceWith(document.createTextNode(`\`${txt}\``));
      }
    });

    return (clone.innerText || clone.textContent || "")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }

  function extractConversationFromDOM() {
    const turns = [];
    const artifacts = [];

    if (IS_CLAUDE) {
      const selectors =
        '[data-testid="user-message"], .font-user-message, .font-claude-message, .font-claude-response';
      const nodes = Array.from(document.querySelectorAll(selectors));
      const topNodes = nodes.filter(
        (n) => !nodes.some((other) => other !== n && other.contains(n))
      );

      topNodes.forEach((node, idx) => {
        const isUser =
          node.matches('[data-testid="user-message"], .font-user-message') ||
          Boolean(node.closest('[data-testid="user-message"]'));
        const role = isUser ? "user" : "assistant";
        const content = domNodeToMarkdown(node);
        if (content) {
          turns.push({ turn_index: idx, turn_uid: `dom-${idx}-${role}`, role, content });
        }
      });

      document
        .querySelectorAll('[data-testid*="artifact"], [aria-label*="Artifact"] pre, .artifact-panel pre')
        .forEach((panel, i) => {
          const text = (panel.textContent || "").trim();
          if (text.length > 40) {
            artifacts.push({
              key: `claude-artifact-${i}`,
              kind: "claude-artifact",
              title: document.title.replace(/\s*[-–|]\s*Claude.*$/i, "") || `Artifact ${i + 1}`,
              content: text,
            });
          }
        });
    } else if (IS_GEMINI) {
      Array.from(document.querySelectorAll("user-query, model-response")).forEach((node, idx) => {
        const isUser = node.tagName.toLowerCase() === "user-query";
        const role = isUser ? "user" : "assistant";
        const target = isUser
          ? node.querySelector(".query-text") || node
          : node.querySelector("message-content, .model-response-text") || node;
        const content = domNodeToMarkdown(target);
        if (content) {
          turns.push({ turn_index: idx, turn_uid: `dom-${idx}-${role}`, role, content });
        }
      });

      document.querySelectorAll("immersive-panel, code-immersive-panel").forEach((cn, i) => {
        const text = domNodeToMarkdown(cn);
        if (text.length > 40) {
          artifacts.push({
            key: `gemini-canvas-${i}`,
            kind: "gemini-canvas",
            title: `Gemini Canvas ${i + 1}`,
            content: text,
          });
        }
      });
    } else if (IS_CHATGPT) {
      Array.from(document.querySelectorAll("[data-message-author-role]")).forEach((node, idx) => {
        const author = node.getAttribute("data-message-author-role");
        if (author !== "user" && author !== "assistant") return;
        const content = domNodeToMarkdown(node);
        if (content) {
          turns.push({ turn_index: idx, turn_uid: `dom-${idx}-${author}`, role: author, content });
        }
      });
    }

    return { turns, artifacts };
  }

  function setStatus(stateKind, text) {
    const dot = document.getElementById("acb-dot");
    const label = document.getElementById("acb-pill-label");
    if (dot) {
      dot.classList.toggle("offline", stateKind === "offline");
      dot.classList.toggle("warn", stateKind === "warn");
    }
    if (label && text) label.textContent = text;
  }

  async function passiveSyncIfChanged() {
    lastSyncRunAt = Date.now();
    const sessionId = detectSessionId();
    if (!sessionId) return;

    const { turns, artifacts } = extractConversationFromDOM();
    if (!turns.length) {
      const mainEl = document.querySelector("main");
      if (mainEl && (mainEl.innerText || "").trim().length > 600) {
        setStatus("warn", "Continuity (화면 셀렉터 점검 필요)");
      }
      return;
    }

    const rawTitle = (document.title || "")
      .replace(/\s*[-–—|]\s*(Claude|Google Gemini|Gemini|ChatGPT).*$/i, "")
      .trim();
    const title = rawTitle || turns[0].content.slice(0, 60);

    const payload = {
      session_id: sessionId,
      source: SOURCE_NAME,
      account_hint: detectAccountHint(),
      title,
      url: location.href,
      status: "active",
      turns,
      artifacts,
    };

    const hash = simpleHash(
      JSON.stringify({
        s: sessionId,
        t: turns.map((x) => x.content),
        a: artifacts.map((x) => x.content),
      })
    );
    if (hash === lastPayloadHash) return;
    lastPayloadHash = hash;

    const resp = await chrome.runtime.sendMessage({
      type: "INGEST_BROWSER_SESSION",
      payload,
    });

    if (resp && resp.ok) {
      setStatus("online", `Continuity · ${turns.length}스텝 동기화됨`);
    } else {
      setStatus("offline", "Continuity 오프라인");
    }

    checkMemoryLookupTag(turns, sessionId);
  }

  function checkMemoryLookupTag(turns, currentSid) {
    const lastAssistant = [...turns].reverse().find((t) => t.role === "assistant");
    if (!lastAssistant) return;
    const m = lastAssistant.content.match(/\[MEMORY_LOOKUP:\s*([^\]]+)\]/i);
    if (!m) return;
    const query = m[1].trim();
    const key = `${currentSid}:${lastAssistant.turn_index}:${query}`;
    if (key === lastHandledLookup) return;
    lastHandledLookup = key;

    const banner = document.getElementById("acb-lookup-banner");
    const qSpan = document.getElementById("acb-lookup-query");
    if (banner && qSpan) {
      qSpan.textContent = query;
      banner.dataset.query = query;
      banner.classList.remove("acb-hidden");
    }
  }

  function findChatEditor() {
    if (IS_CLAUDE) {
      return (
        document.querySelector('div.ProseMirror[contenteditable="true"]') ||
        document.querySelector('fieldset [contenteditable="true"]') ||
        document.querySelector("textarea")
      );
    }
    if (IS_GEMINI) {
      return (
        document.querySelector('rich-textarea .ql-editor[contenteditable="true"]') ||
        document.querySelector('div[contenteditable="true"][role="textbox"]') ||
        document.querySelector("textarea")
      );
    }
    if (IS_CHATGPT) {
      return (
        document.querySelector('#prompt-textarea[contenteditable="true"]') ||
        document.querySelector("textarea#prompt-textarea") ||
        document.querySelector('[contenteditable="true"]')
      );
    }
    return document.querySelector('[contenteditable="true"], textarea');
  }

  function insertTextIntoEditor(editor, text) {
    if (!editor) {
      throw new Error("채팅 입력창을 찾지 못했습니다.");
    }
    editor.focus();
    if (editor.tagName.toLowerCase() === "textarea") {
      editor.value = text;
      editor.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }

    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(editor);
    selection.removeAllRanges();
    selection.addRange(range);

    const ok = document.execCommand("insertText", false, text);
    if (!ok) {
      editor.textContent = text;
      editor.dispatchEvent(new InputEvent("input", { bubbles: true, data: text }));
    }
  }

  function tryAttachMarkdownFile(filename, markdownContent) {
    try {
      const file = new File([markdownContent], filename, { type: "text/markdown" });
      const dt = new DataTransfer();
      dt.items.add(file);

      const fileInput = document.querySelector('input[type="file"]');
      if (fileInput) {
        fileInput.files = dt.files;
        fileInput.dispatchEvent(new Event("change", { bubbles: true }));
        return true;
      }

      const editor = findChatEditor();
      if (editor) {
        const dropEvent = new DragEvent("drop", {
          bubbles: true,
          cancelable: true,
          dataTransfer: dt,
        });
        editor.dispatchEvent(dropEvent);
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function applyHandoffToCurrentPage(handoff, attachFile = true, autoSubmit = false) {
    currentBoundOriginSessionId = handoff.session?.session_id || null;
    let attached = false;
    if (attachFile && handoff.vault_markdown && handoff.vault_filename) {
      attached = tryAttachMarkdownFile(handoff.vault_filename, handoff.vault_markdown);
    }

    const editor = findChatEditor();
    const promptToInsert = attached
      ? handoff.prompt_capsule
      : `${handoff.prompt_capsule}\n\n---\n\n${handoff.vault_markdown.slice(0, 35000)}`;
    insertTextIntoEditor(editor, promptToInsert);

    if (autoSubmit) {
      await new Promise((r) => setTimeout(r, 450));
      const sendBtn = document.querySelector(
        'button[aria-label*="Send"], button[aria-label*="보내기"], button[data-testid="send-button"]'
      );
      if (sendBtn && !sendBtn.disabled) {
        sendBtn.click();
      }
    }
    return { attached, injectedChars: promptToInsert.length };
  }

  function mountFloatingWidget() {
    if (document.getElementById("acb-floating-root")) return;

    const root = document.createElement("div");
    root.id = "acb-floating-root";
    root.innerHTML = `
      <div id="acb-lookup-banner" class="acb-lookup-banner acb-hidden">
        <div style="margin-bottom:6px;">
          <strong>과거 기록 조회 요청:</strong> <code id="acb-lookup-query"></code>
        </div>
        <div class="acb-btn-row">
          <button id="acb-btn-supply-evidence" class="acb-btn acb-btn-primary">조회 결과 주입</button>
          <button id="acb-btn-dismiss-lookup" class="acb-btn acb-btn-sec">닫기</button>
        </div>
      </div>

      <div id="acb-drawer" class="acb-drawer acb-hidden">
        <div class="acb-drawer-title">
          <span>AI Continuity — 이전 세션 이어받기</span>
          <button id="acb-btn-refresh-list" class="acb-btn-sec" style="border-radius:5px;padding:2px 8px;font-size:11px;cursor:pointer;">새로고침</button>
        </div>
        <select id="acb-session-select" class="acb-select">
          <option value="">세션 목록 불러오는 중...</option>
        </select>
        <div class="acb-btn-row">
          <button id="acb-btn-inject" class="acb-btn acb-btn-primary">현재 입력창에 이어받기 주입</button>
        </div>
        <div id="acb-drawer-note" class="acb-note"></div>
      </div>

      <div id="acb-pill" class="acb-pill" title="클릭하여 다른 계정·모델의 세션을 현재 탭으로 이어받기">
        <span id="acb-dot" class="acb-status-dot"></span>
        <span id="acb-pill-label">Continuity 대기중</span>
      </div>
    `;
    document.body.appendChild(root);

    const drawer = document.getElementById("acb-drawer");
    const selectEl = document.getElementById("acb-session-select");
    const noteEl = document.getElementById("acb-drawer-note");

    async function loadSessionOptions() {
      selectEl.innerHTML = `<option value="">불러오는 중...</option>`;
      noteEl.textContent = "";
      const resp = await chrome.runtime.sendMessage({ type: "LIST_SESSIONS" });
      if (!resp || !resp.ok) {
        selectEl.innerHTML = `<option value="">로컬 데몬 오프라인</option>`;
        noteEl.textContent = resp?.error || "데스크톱 앱 또는 start_silent.bat을 실행하세요.";
        setStatus("offline", "Continuity 오프라인");
        return;
      }
      setStatus("online");
      const sessions = resp.data.sessions || [];
      if (!sessions.length) {
        selectEl.innerHTML = `<option value="">저장된 세션 없음</option>`;
        return;
      }
      selectEl.innerHTML = sessions
        .slice(0, 30)
        .map(
          (s) =>
            `<option value="${s.session_id}">[${s.source}] ${s.title.slice(0, 36)} (대화 ${
              s.episode_count || 0
            }회)</option>`
        )
        .join("");
    }

    document.getElementById("acb-pill").addEventListener("click", async () => {
      const willOpen = drawer.classList.contains("acb-hidden");
      drawer.classList.toggle("acb-hidden");
      if (willOpen) {
        await loadSessionOptions();
      }
    });

    document.getElementById("acb-btn-refresh-list").addEventListener("click", async () => {
      await chrome.runtime.sendMessage({ type: "TRIGGER_LOCAL_SYNC" });
      await loadSessionOptions();
    });

    document.getElementById("acb-btn-inject").addEventListener("click", async () => {
      const sid = selectEl.value;
      if (!sid) return;
      const btn = document.getElementById("acb-btn-inject");
      const orig = btn.textContent;
      btn.textContent = "패킷 생성 및 주입 중...";
      noteEl.textContent = "";
      try {
        const resp = await chrome.runtime.sendMessage({
          type: "GET_HANDOFF",
          sessionId: sid,
          recentEpisodes: 6,
        });
        if (!resp || !resp.ok) {
          throw new Error(resp?.error || "이어받기 요청 오류");
        }
        await applyHandoffToCurrentPage(resp.data, true, false);
        drawer.classList.add("acb-hidden");
        setStatus("online", "이어받기 주입됨");
      } catch (err) {
        noteEl.textContent = `오류: ${err.message}`;
      } finally {
        btn.textContent = orig;
      }
    });

    document.getElementById("acb-btn-supply-evidence").addEventListener("click", async () => {
      const banner = document.getElementById("acb-lookup-banner");
      const query = banner.dataset.query || "";
      if (!query) return;
      const resp = await chrome.runtime.sendMessage({
        type: "SEARCH_VAULT",
        query,
        sessionId: currentBoundOriginSessionId || undefined,
        limit: 6,
      });
      if (resp && resp.ok) {
        const editor = findChatEditor();
        insertTextIntoEditor(editor, resp.data.evidence_reply_markdown);
        banner.classList.add("acb-hidden");
      }
    });

    document.getElementById("acb-btn-dismiss-lookup").addEventListener("click", () => {
      document.getElementById("acb-lookup-banner").classList.add("acb-hidden");
    });
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    (async () => {
      try {
        if (message.type === "APPLY_HANDOFF_TO_DOM") {
          const res = await applyHandoffToCurrentPage(
            message.handoff,
            message.attachFile !== false,
            Boolean(message.autoSubmit)
          );
          sendResponse({ ok: true, ...res });
          return;
        }
        if (message.type === "FORCE_CAPTURE_NOW") {
          lastPayloadHash = "";
          await passiveSyncIfChanged();
          sendResponse({ ok: true });
          return;
        }
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
    })();
    return true;
  });

  function scheduleSyncThrottled() {
    const elapsed = Date.now() - lastSyncRunAt;
    if (syncTimer) return;
    const waitMs = elapsed > 4000 ? 1200 : 2800;
    syncTimer = setTimeout(() => {
      syncTimer = null;
      requestAnimationFrame(() => {
        passiveSyncIfChanged();
      });
    }, waitMs);
  }

  mountFloatingWidget();
  scheduleSyncThrottled();

  const observer = new MutationObserver(() => {
    if (!document.getElementById("acb-floating-root")) {
      mountFloatingWidget();
    }
    scheduleSyncThrottled();
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();
