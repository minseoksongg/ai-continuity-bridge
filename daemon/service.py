"""Core domain service: incremental sync, episode-based handoff composer, hybrid search, and diagnostics."""
from __future__ import annotations

import hashlib
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
from datetime import datetime
from typing import Any

from . import APP_VERSION
from .db import DEFAULT_DB_PATH, ContinuityDB
from .ingest import TranscriptIngestor
from .paths import (
    app_root,
    extension_dir,
    is_frozen,
    load_config,
    now_iso,
    public_config,
    save_config,
    scrub_secrets,
    startup_cmd_path,
)

# Strict structural rule pattern (excludes casual conversational remarks like '조심', '주의')
_STRICT_RULE_RE = re.compile(
    r"(금지|하지\s*마|만들지\s*마|쓰지\s*마|건드리지\s*마|유지해|유지하|규칙|원칙|필수|제약조건|MUST\s+NOT|DO\s+NOT|NEVER\b|REQUIRED\b)",
    re.IGNORECASE,
)
_HANGUL_CHAR_RE = re.compile(r"[가-힣]")
CREATE_NO_WINDOW = 0x08000000


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ko_count = len(_HANGUL_CHAR_RE.findall(text))
    other_count = max(0, len(text) - ko_count)
    return int(round(ko_count * 0.92 + other_count * 0.27))


def inspect_workspace_git_state(
    cwd: str, touched_files: list[str], session_updated_iso: str
) -> dict[str, Any]:
    """Read live git branch/status and check if touched files changed on disk after session end."""
    out: dict[str, Any] = {
        "exists": False,
        "branch": "",
        "git_status_lines": [],
        "modified_since_session": [],
    }
    if not cwd:
        return out
    p = pathlib.Path(cwd)
    if not p.is_dir():
        return out
    out["exists"] = True

    flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            ["git", "status", "--short", "--branch"],
            cwd=str(p),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1.2,
            creationflags=flags,
        )
        if res.returncode == 0 and res.stdout.strip():
            lines = [ln.rstrip() for ln in res.stdout.splitlines() if ln.strip()]
            if lines and lines[0].startswith("## "):
                out["branch"] = lines[0][3:].split("...")[0].strip()
                out["git_status_lines"] = lines[1:16]
            else:
                out["git_status_lines"] = lines[:16]
    except Exception:
        pass

    sess_dt = _parse_iso(session_updated_iso)
    sess_ts = sess_dt.timestamp() if sess_dt else 0.0
    for fp in touched_files[:15]:
        fpath = pathlib.Path(fp)
        if not fpath.is_absolute():
            fpath = p / fpath
        try:
            if fpath.is_file() and sess_ts > 0 and (fpath.stat().st_mtime - sess_ts) > 15.0:
                out["modified_since_session"].append(str(fpath))
        except OSError:
            continue
    return out


def format_evidence_reply(query: str, matches: list[dict[str, Any]]) -> str:
    if not matches:
        return (
            f"[기록 조회 결과: `{query}`]\n"
            "일치하는 대화 에피소드·문서·결정 기록이 없습니다. 다른 검색어나 `#턴번호`, `#ep번호`로 조회해 보세요."
        )
    lines = [
        f"# [기록 조회 결과: `{query}` ({len(matches)}건)]",
        "",
    ]
    for m in matches:
        kind = m.get("doc_kind", "episode")
        ch = " · ".join(m.get("match_channels") or [])
        loc = (
            f"Episode #{m['episode_index']} (Turns #{m['turn_index']}~#{m['turn_end']})"
            if m.get("episode_index", -1) >= 0
            else f"{kind.upper()}"
        )
        lines.append(
            f"## {loc} — {m.get('session_title') or m['session_id']} (`{m['session_id']}` | {ch})"
        )
        if m.get("files_touched"):
            lines.append(
                "- 관련 파일: " + ", ".join(f"`{f}`" for f in m["files_touched"][:8])
            )
        lines.append(str(m.get("content") or "")[:3600])
        lines.append("")
    return "\n".join(lines)


class ContinuityService:
    """Domain facade shared by HTTP server, Desktop WebView, and MCP server."""

    def __init__(self, db_path: pathlib.Path = DEFAULT_DB_PATH) -> None:
        self.db = ContinuityDB(db_path)
        self.ingestor = TranscriptIngestor(self.db)
        self._stop_event = threading.Event()
        self._sync_thread: threading.Thread | None = None
        self._subscribers_lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self.last_sync_at: str = ""
        self.last_sync_stats: dict[str, int] = {}

    def subscribe_events(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=32)
        with self._subscribers_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe_events(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._subscribers_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish_event(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        payload = {"type": event_type, "at": now_iso(), **(data or {})}
        with self._subscribers_lock:
            dead: list[queue.Queue[dict[str, Any]]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for dq in dead:
                self._subscribers.remove(dq)

    def sync(self) -> dict[str, int]:
        stats = self.ingestor.sync_all_local()
        self.last_sync_at = now_iso()
        self.last_sync_stats = stats
        if sum(stats.values()) > 0:
            self.publish_event("sync", {"stats": stats})
        return stats

    def start_background_sync(self, interval_sec: float = 4.0) -> None:
        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.sync()
                except Exception as exc:
                    sys.stderr.write(f"[sync-warn] {exc}\n")
                self._stop_event.wait(interval_sec)

        self._sync_thread = threading.Thread(
            target=_loop, daemon=True, name="continuity-sync"
        )
        self._sync_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.publish_event("shutdown", {})

    def get_settings(self) -> dict[str, Any]:
        return public_config(load_config())

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        prev = load_config()
        if patch.get("gemini_api_key") == "__KEEP__":
            patch = dict(patch)
            patch.pop("gemini_api_key", None)
        updated = save_config(patch)
        if updated.get("embed_provider") != prev.get("embed_provider"):
            threading.Thread(
                target=self.db.rebuild_all_derived,
                daemon=True,
                name="continuity-reindex",
            ).start()
        pub = public_config(updated)
        self.publish_event("settings", pub)
        return pub

    def health_summary(self) -> dict[str, Any]:
        sessions = self.db.list_sessions(limit=500)
        db_bytes = self.db.db_path.stat().st_size if self.db.db_path.is_file() else 0
        exe_file = app_root() / "AIContinuityBridge.exe"
        mcp_cmd = str(exe_file) if exe_file.is_file() else sys.executable
        mcp_args = (
            ["--mcp"]
            if exe_file.is_file()
            else [str(app_root() / "daemon" / "mcp_server.py")]
        )
        return {
            "version": APP_VERSION,
            "frozen": is_frozen(),
            "app_root": str(app_root()),
            "db_path": str(self.db.db_path),
            "db_size_bytes": db_bytes,
            "extension_path": str(extension_dir()),
            "autostart_enabled": startup_cmd_path().is_file(),
            "session_count": len(sessions),
            "last_sync_at": self.last_sync_at,
            "last_sync_stats": self.last_sync_stats,
            "settings": self.get_settings(),
            "mcp_config": {
                "mcpServers": {
                    "ai-continuity-bridge": {"command": mcp_cmd, "args": mcp_args}
                }
            },
        }

    def list_sessions(
        self, source: str | None = None, limit: int = 120
    ) -> list[dict[str, Any]]:
        return self.db.list_sessions(source=source, limit=limit)

    def get_session_detail(
        self, session_id: str, episode_limit: int = 80
    ) -> dict[str, Any]:
        sess = self.db.get_session(session_id)
        if sess is None:
            raise KeyError(f"Session not found: {session_id}")
        cwd = sess.get("cwd") or ""
        return {
            "session": sess,
            "episodes": self.db.get_episodes(
                session_id, limit=episode_limit, newest_first=True
            ),
            "context_curve": self.db.get_context_curve(session_id),
            "artifacts": self.db.get_artifacts(session_id, project_cwd=cwd),
            "decisions": self.db.get_decisions(session_id, project_cwd=cwd),
        }

    def get_episode_spans(
        self, session_id: str, start_turn: int, end_turn: int
    ) -> list[dict[str, Any]]:
        return self.db.get_turns(
            session_id, start_index=start_turn, end_index=end_turn, limit=250
        )

    def ingest_browser(self, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.ingestor.ingest_browser_payload(payload)
        self.publish_event("ingest", {"session_id": res["session_id"]})
        return res

    def add_decision(
        self,
        *,
        session_id: str,
        category: str,
        summary: str,
        project_cwd: str = "",
        supersedes_id: int | None = None,
    ) -> int:
        clean_summary = scrub_secrets(summary).strip()
        if not session_id or not clean_summary:
            raise ValueError("session_id and summary are required")
        did = self.db.add_decision(
            session_id=session_id,
            category=category,
            summary=clean_summary,
            project_cwd=project_cwd,
            supersedes_id=supersedes_id,
        )
        self.publish_event("decision", {"session_id": session_id, "decision_id": did})
        return did

    def search_vault(
        self,
        query: str,
        session_id: str | None = None,
        project_cwd: str | None = None,
        doc_kind: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        res = self.db.search_vault(
            query,
            session_id=session_id,
            project_cwd=project_cwd,
            doc_kind=doc_kind,
            limit=limit,
        )
        matches = res["matches"]
        return {
            "query": query,
            "parsed": res["parsed"],
            "matches": matches,
            "evidence_reply_markdown": format_evidence_reply(query, matches),
        }

    def build_handoff(
        self,
        session_id: str,
        *,
        recent_episodes: int = 6,
        max_vault_chars: int = 120_000,
        target_platform: str = "universal",
        include_goal: bool = True,
        include_decisions: bool = True,
        include_git_state: bool = True,
        include_artifacts: bool = True,
        include_history_summary: bool = True,
    ) -> dict[str, Any]:
        session = self.db.get_session(session_id)
        if session is None:
            raise KeyError(f"Session not found: {session_id}")

        cwd = session.get("cwd") or ""
        episodes = self.db.get_episodes(session_id)
        artifacts = self.db.get_artifacts(session_id, project_cwd=cwd)
        decisions = self.db.get_decisions(session_id, project_cwd=cwd)

        compaction_eps = [ep for ep in episodes if ep["is_compaction"] and ep["assistant_content"]]
        latest_compaction = compaction_eps[-1] if compaction_eps else None

        dialog_eps = [ep for ep in episodes if not ep["is_compaction"]]
        user_eps = [ep for ep in dialog_eps if ep["user_content"].strip()]
        initial_goal = (
            user_eps[0]["user_content"][:1200] if user_eps else "(초기 요청 없음)"
        )
        latest_intent = (
            user_eps[-1]["user_content"][:1200]
            if len(user_eps) > 1
            else initial_goal
        )

        file_counts: dict[str, int] = {}
        recent_files: list[str] = []
        tool_errors: list[str] = []
        total_tool_calls: dict[str, int] = {}

        for ep in reversed(dialog_eps):
            for fp in reversed(ep.get("files_touched") or []):
                file_counts[fp] = file_counts.get(fp, 0) + 1
                if fp not in recent_files:
                    recent_files.append(fp)
            for ts_item in ep.get("tool_summary") or []:
                nm = ts_item["name"]
                total_tool_calls[nm] = total_tool_calls.get(nm, 0) + int(ts_item["count"])
            for err in ep.get("tool_errors") or []:
                if len(tool_errors) < 5:
                    tool_errors.append(
                        f"[Ep #{ep['episode_index']}] {err[:220].replace(chr(10), ' ')}"
                    )
        recent_files = recent_files[:20]
        tool_errors.reverse()

        git_state = (
            inspect_workspace_git_state(cwd, recent_files, session.get("updated_at") or "")
            if include_git_state and cwd
            else {"exists": False, "branch": "", "git_status_lines": [], "modified_since_session": []}
        )

        constraints = self._extract_constraints(user_eps, decisions)
        active_decs = [
            f"[{d['category'].upper()}{' · 폴더공통' if d.get('inherited') else ''}] {d['summary']}"
            for d in decisions
            if d["status"] == "active" and d["category"] != "constraint"
        ]
        superseded_decs = [
            f"[대체됨 #{d['id']} → #{d['superseded_by']}] {d['summary']}"
            for d in decisions
            if d["status"] == "superseded"
        ]

        post_compact_eps = (
            [
                ep
                for ep in dialog_eps
                if ep["episode_index"] > latest_compaction["episode_index"]
            ]
            if latest_compaction
            else dialog_eps
        )
        # Ensure we still show recent dialog even if compaction just occurred
        working_eps = post_compact_eps if len(post_compact_eps) >= 2 else dialog_eps
        older_eps = (
            working_eps[:-recent_episodes]
            if len(working_eps) > recent_episodes
            else []
        )
        recent_eps = working_eps[-recent_episodes:] if recent_episodes > 0 else []

        short_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)[:28]
        vault_filename = f"continuity_record_{short_id}.md"
        vault_md = self._render_vault_markdown(
            session, episodes, artifacts, recent_files, max_vault_chars
        )
        vault_hash = _sha256(vault_md)

        prompt_capsule = self._render_handoff_prompt(
            session=session,
            total_episodes=len(dialog_eps),
            vault_filename=vault_filename,
            vault_hash=vault_hash,
            latest_compaction=latest_compaction,
            initial_goal=initial_goal,
            latest_intent=latest_intent,
            constraints=constraints if include_decisions else [],
            active_decs=active_decs if include_decisions else [],
            superseded_decs=superseded_decs if include_decisions else [],
            tool_errors=tool_errors if include_decisions else [],
            git_state=git_state,
            artifacts=artifacts if include_artifacts else [],
            recent_files=recent_files if include_artifacts else [],
            file_counts=file_counts,
            older_eps=older_eps if include_history_summary else [],
            recent_eps=recent_eps,
            include_goal=include_goal,
            include_git_state=include_git_state,
        )

        prompt_tokens = estimate_tokens(prompt_capsule)
        vault_tokens = estimate_tokens(vault_md)

        return {
            "session": session,
            "prompt_capsule": prompt_capsule,
            "vault_filename": vault_filename,
            "vault_markdown": vault_md,
            "vault_sha256": vault_hash,
            "git_state": git_state,
            "manifest": {
                "version": APP_VERSION,
                "generated_at": now_iso(),
                "target_platform": target_platform,
                "session_id": session_id,
                "source": session["source"],
                "episode_count": len(dialog_eps),
                "turn_count": session["turn_count"],
                "vault_sha256": vault_hash,
                "prompt_sha256": _sha256(prompt_capsule),
            },
            "stats": {
                "total_episodes": len(dialog_eps),
                "total_turns": session["turn_count"],
                "artifacts_count": len(artifacts),
                "prompt_chars": len(prompt_capsule),
                "prompt_tokens": prompt_tokens,
                "vault_chars": len(vault_md),
                "vault_tokens": vault_tokens,
            },
        }

    def _extract_constraints(
        self,
        user_eps: list[dict[str, Any]],
        decisions: list[dict[str, Any]],
    ) -> list[str]:
        out = [
            f"[고정 제약{' · 폴더공통' if d.get('inherited') else ''}] {d['summary']}"
            for d in decisions
            if d["status"] == "active" and d["category"] == "constraint"
        ]
        for ep in user_eps:
            for line in ep["user_content"].splitlines():
                s = line.strip().lstrip("-*•0123456789. ").strip()
                if (
                    10 <= len(s) <= 200
                    and not s.endswith("?")
                    and _STRICT_RULE_RE.search(s)
                    and s not in out
                ):
                    out.append(s)
        return out[:10]

    def _render_handoff_prompt(
        self,
        *,
        session: dict[str, Any],
        total_episodes: int,
        vault_filename: str,
        vault_hash: str,
        latest_compaction: dict[str, Any] | None,
        initial_goal: str,
        latest_intent: str,
        constraints: list[str],
        active_decs: list[str],
        superseded_decs: list[str],
        tool_errors: list[str],
        git_state: dict[str, Any],
        artifacts: list[dict[str, Any]],
        recent_files: list[str],
        file_counts: dict[str, int],
        older_eps: list[dict[str, Any]],
        recent_eps: list[dict[str, Any]],
        include_goal: bool,
        include_git_state: bool,
    ) -> str:
        lines = [
            f"# [작업 이어받기 패킷 — {session['title']}]",
            "",
            f"- 원본 세션: `{session['session_id']}` (소스: `{session['source']}`, 모델: `{session.get('model') or 'N/A'}`, 대화 `{total_episodes}`회 / 전체 스텝 `{session.get('turn_count', 0)}`건)",
            f"- 상세 기록 파일: `{vault_filename}` (SHA-256: `{vault_hash[:16]}`)",
            "",
        ]

        sec_no = 1
        if include_goal:
            if latest_compaction is not None:
                lines.extend(
                    [
                        f"## {sec_no}. 직전 압축 요약 (Episode #{latest_compaction['episode_index']})",
                        latest_compaction["assistant_content"].strip()[:3600],
                        "",
                        f"### {sec_no}-1. 핵심 목표 및 최신 지시",
                    ]
                )
            else:
                lines.append(f"## {sec_no}. 핵심 목표 및 최신 지시")
            lines.append(f"- 초기 목표: {initial_goal}")
            if latest_intent != initial_goal:
                lines.append(f"- 직전 사용자 지시: {latest_intent}")
            lines.append("")
            sec_no += 1

        if include_git_state and (session.get("cwd") or git_state.get("exists")):
            br = git_state.get("branch") or session.get("git_branch") or ""
            br_str = f" (branch: `{br}`)" if br else ""
            lines.append(f"## {sec_no}. 작업 디렉터리 및 디스크 현재 상태")
            lines.append(f"- 작업 경로: `{session.get('cwd')}`{br_str}")
            if git_state.get("git_status_lines"):
                lines.append(
                    "- 현재 미커밋 변경(`git status --short`): "
                    + ", ".join(f"`{ln}`" for ln in git_state["git_status_lines"][:10])
                )
            if git_state.get("modified_since_session"):
                lines.append(
                    "- 세션 종료 후 디스크에서 추가 변경된 파일(재확인 필요): "
                    + ", ".join(f"`{os.path.basename(p)}`" for p in git_state["modified_since_session"][:8])
                )
            lines.append("")
            sec_no += 1

        if constraints or active_decs or superseded_decs or tool_errors:
            lines.append(f"## {sec_no}. 결정 사항 · 제약조건 · 실패 우회 기록")
            for c in constraints:
                lines.append(f"- 제약: {c}")
            for d in active_decs:
                lines.append(f"- 확정 결정: {d}")
            for s in superseded_decs[-5:]:
                lines.append(f"- 폐기된 구결정(재적용 주의): {s}")
            for e in tool_errors:
                lines.append(f"- 최근 도구 오류: {e}")
            lines.append("")
            sec_no += 1

        if artifacts or recent_files:
            lines.append(f"## {sec_no}. 수정 파일 및 참조 문서")
            if recent_files:
                formatted_files = [
                    f"`{fp}` ({file_counts.get(fp, 1)}회)" if file_counts.get(fp, 1) > 1 else f"`{fp}`"
                    for fp in recent_files[:12]
                ]
                lines.append("- 수정 파일: " + ", ".join(formatted_files))
            for a in artifacts[:6]:
                lines.append(f"- 문서 `{a['title']}` (`{a['kind']}`, v{a['version']})")
            lines.append("")
            sec_no += 1

        if older_eps:
            step = max(1, len(older_eps) // 8)
            sampled = [ep for i, ep in enumerate(older_eps) if i % step == 0 or i == len(older_eps) - 1][:10]
            lines.append(f"## {sec_no}. 이전 대화 경과 요약 (이전 에피소드 {len(older_eps)}건)")
            for ep in sampled:
                u_one = re.sub(r"\s+", " ", ep["user_content"]).strip()[:110]
                a_one = re.sub(r"\s+", " ", ep["assistant_content"]).strip()[:130]
                tool_badge = f" [도구 {ep['tool_step_count']}회]" if ep["tool_step_count"] else ""
                lines.append(
                    f"- `Ep #{ep['episode_index']}`{tool_badge} 사용자: {u_one or '(연속 실행)'}"
                    + (f" → 응답: {a_one}" if a_one else "")
                )
            lines.append("")
            sec_no += 1

        if recent_eps:
            lines.append(f"## {sec_no}. 최근 대화 에피소드 원문 (최근 {len(recent_eps)}회 질의응답)")
            for ep in recent_eps:
                lines.append(f"### Episode #{ep['episode_index']} (Turns #{ep['start_turn_index']}~#{ep['end_turn_index']})")
                if ep["user_content"]:
                    u_txt = ep["user_content"].strip()
                    if len(u_txt) > 1400:
                        u_txt = u_txt[:1250] + f"\n… (`{vault_filename}` Ep #{ep['episode_index']} 참조)"
                    lines.append(f"**[사용자]**\n{u_txt}\n")
                if ep["tool_step_count"] > 0 or ep["files_touched"]:
                    t_brief = ", ".join(
                        f"{t['name']}×{t['count']}" for t in (ep.get("tool_summary") or [])[:6]
                    )
                    f_brief = (
                        " | 수정: " + ", ".join(f"`{os.path.basename(f)}`" for f in ep["files_touched"][:5])
                        if ep["files_touched"]
                        else ""
                    )
                    lines.append(f"> 실행 요약: 도구 {ep['tool_step_count']}회 ({t_brief}){f_brief}\n")
                if ep["assistant_content"]:
                    a_txt = ep["assistant_content"].strip()
                    if len(a_txt) > 1800:
                        a_txt = a_txt[:1600] + f"\n… (`{vault_filename}` Ep #{ep['episode_index']} 참조)"
                    lines.append(f"**[이전 모델 응답]**\n{a_txt}\n")
            sec_no += 1

        lines.extend(
            [
                f"## {sec_no}. 세부 원문 조회 안내",
                "- 특정 코드나 과거 논의 원문이 추가로 필요하면 `[MEMORY_LOOKUP: 검색어]` 또는 `[MEMORY_LOOKUP: #ep번호]`를 요청하거나 MCP `continuity_search_vault` 도구를 호출하세요.",
                "",
                "---",
                "위 상태와 디스크의 실제 파일을 기준으로 중단된 지점부터 이어서 진행하세요.",
            ]
        )
        return "\n".join(lines)

    def _render_vault_markdown(
        self,
        session: dict[str, Any],
        episodes: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        recent_files: list[str],
        max_chars: int,
    ) -> str:
        head = [
            f"# 대화 보관소 기록 — {session['title']}",
            f"- **Session ID:** `{session['session_id']}`",
            f"- **Source:** `{session['source']}` (`{session.get('account_hint') or 'default'}`) | **Model:** `{session.get('model') or 'N/A'}`",
            f"- **Working Dir:** `{session.get('cwd') or 'N/A'}` | **Episodes:** `{len(episodes)}` | **Exported:** `{now_iso()}`",
            "",
        ]
        if recent_files:
            head.extend(["## 수정된 파일 목록", *[f"- `{fp}`" for fp in recent_files], ""])

        art_blocks: list[str] = []
        used_art = 0
        if artifacts:
            art_blocks.append("## 관련 문서 및 계획")
            for art in artifacts:
                body = art["content"].strip()[:18_000]
                entry = f"### [{art['kind']}] {art['title']} (v{art['version']})\n{body}\n"
                if used_art + len(entry) > max_chars // 2:
                    break
                art_blocks.append(entry)
                used_art += len(entry)

        prefix = "\n".join(head + art_blocks) + "\n## 에피소드별 대화 및 추론 기록\n\n"
        budget = max(18_000, max_chars - len(prefix))

        packed: list[str] = []
        used = 0
        for ep in reversed(episodes):
            parts = [
                f"### Episode #{ep['episode_index']} (Turns #{ep['start_turn_index']}~#{ep['end_turn_index']} · {ep['ended_at']})"
            ]
            if ep["is_compaction"]:
                parts.append(f"**[컴팩션 요약]**\n{ep['assistant_content'][:6000]}")
            else:
                if ep["user_content"]:
                    parts.append(f"**[사용자]**\n{ep['user_content'][:4000]}")
                if ep["thinking_preview"]:
                    parts.append(f"<thinking>\n{ep['thinking_preview'][:1600]}\n</thinking>")
                if ep["tool_summary"]:
                    t_line = ", ".join(
                        f"{t['name']}×{t['count']}" for t in ep["tool_summary"]
                    )
                    parts.append(f"- 도구 실행 ({ep['tool_step_count']}회): {t_line}")
                if ep["files_touched"]:
                    parts.append(
                        "- 수정 파일: " + ", ".join(f"`{f}`" for f in ep["files_touched"])
                    )
                if ep["assistant_content"]:
                    body = ep["assistant_content"].strip()
                    if len(body) > 6500:
                        body = body[:6500] + f"\n… [Ep #{ep['episode_index']} 이하 생략]"
                    parts.append(f"**[모델 응답]**\n{body}")

            block = "\n\n".join(parts) + "\n\n"
            if used + len(block) > budget:
                packed.append(
                    f"> *[이전 에피소드 #0..#{ep['episode_index']} 구간은 보관소 검색으로 조회 가능]*\n\n"
                )
                break
            packed.append(block)
            used += len(block)
        packed.reverse()
        return prefix + "".join(packed)

    def audit_session(self, session_id: str) -> dict[str, Any]:
        session = self.db.get_session(session_id)
        if session is None:
            raise KeyError(f"Session not found: {session_id}")

        events = self.db.get_audit_events(session_id)
        episodes = self.db.get_episodes(session_id, limit=50, newest_first=True)
        curve = self.db.get_context_curve(session_id)
        meta = session.get("meta") or {}

        compactions: list[dict[str, Any]] = []
        prev_dt: datetime | None = None
        for ev in events:
            if ev["kind"] != "compaction":
                continue
            cur_dt = _parse_iso(ev["timestamp"])
            gap_min = (
                round((cur_dt - prev_dt).total_seconds() / 60.0, 1)
                if (prev_dt and cur_dt)
                else None
            )
            if cur_dt:
                prev_dt = cur_dt
            compactions.append(
                {
                    "line": ev["line_no"],
                    "timestamp": ev["timestamp"],
                    "trigger": ev["text_a"] or "auto",
                    "pre_tokens": ev["int_a"],
                    "post_tokens": ev["int_b"],
                    "cumulative_dropped_tokens": ev["int_c"],
                    "gap_minutes": gap_min,
                }
            )

        large_outputs = [
            {
                "line": e["line_no"],
                "timestamp": e["timestamp"],
                "char_len": e["int_a"],
                "size_label": e["text_a"],
                "preview": e["text_b"],
            }
            for e in events
            if e["kind"] == "context_bomb"
        ]
        bulk_dumps = [
            {"line": e["line_no"], "timestamp": e["timestamp"], "command": e["text_a"]}
            for e in events
            if e["kind"] == "bulk_dump"
        ]
        web_searches = [
            {"line": e["line_no"], "timestamp": e["timestamp"], "query": e["text_a"]}
            for e in events
            if e["kind"] == "web_search"
        ]
        file_writes = [
            {
                "line": e["line_no"],
                "timestamp": e["timestamp"],
                "tool": e["text_a"],
                "file": e["text_b"],
            }
            for e in events
            if e["kind"] == "file_write"
        ]
        reanchors = [e for e in events if e["kind"] == "post_compact_read"]
        rate_limits = [
            {"line": e["line_no"], "timestamp": e["timestamp"], "message": e["text_a"]}
            for e in events
            if e["kind"] == "rate_limit"
        ]

        peak_ctx = max(
            int(session.get("peak_context_tokens") or 0),
            max((ep.get("peak_context_tokens", 0) for ep in curve), default=0),
            max((c["pre_tokens"] for c in compactions), default=0),
        )
        max_dropped = max(
            (c["cumulative_dropped_tokens"] for c in compactions), default=0
        )
        rapid = [
            c
            for c in compactions
            if c["gap_minutes"] is not None and c["gap_minutes"] <= 25.0
        ]

        findings = self._build_audit_findings(
            compactions,
            rapid,
            max_dropped,
            large_outputs,
            bulk_dumps,
            web_searches,
            file_writes,
            reanchors,
            rate_limits,
        )
        prescription = self._build_prescription(
            rapid, bulk_dumps, large_outputs, reanchors
        )

        return {
            "session": session,
            "raw_file": str(meta.get("raw_file") or "SQLite 보관소"),
            "raw_size_bytes": int(meta.get("raw_bytes") or 0),
            "metrics": {
                "episode_count": int(session.get("episode_count") or len(curve)),
                "tool_step_count": int(session.get("tool_step_count") or 0),
                "compaction_count": len(compactions),
                "rapid_compaction_count": len(rapid),
                "cumulative_dropped_tokens": max_dropped,
                "peak_context_tokens": peak_ctx,
                "large_output_count": len(large_outputs),
                "bulk_cat_command_count": len(bulk_dumps),
                "web_search_count": len(web_searches),
                "file_write_count": len(file_writes),
                "rate_limit_count": len(rate_limits),
                "post_compact_reanchor_count": len(reanchors),
            },
            "context_curve": curve,
            "findings": findings,
            "compactions": compactions[-16:],
            "large_outputs": large_outputs[-12:],
            "bulk_dump_commands": bulk_dumps[-10:],
            "web_searches": web_searches[-16:],
            "rate_limits": rate_limits[-8:],
            "episodes": episodes,
            "corrective_prompt": prescription,
        }

    def _build_audit_findings(
        self,
        compactions: list[dict[str, Any]],
        rapid: list[dict[str, Any]],
        max_dropped: int,
        large_outputs: list[dict[str, Any]],
        bulk_dumps: list[dict[str, Any]],
        web_searches: list[dict[str, Any]],
        file_writes: list[dict[str, Any]],
        reanchors: list[dict[str, Any]],
        rate_limits: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if compactions:
            min_gap = min(
                (c["gap_minutes"] for c in compactions if c["gap_minutes"] is not None),
                default=None,
            )
            gap_str = f", 최소 간격 {min_gap}분" if min_gap is not None else ""
            out.append(
                {
                    "severity": "high" if (rapid or max_dropped >= 1_000_000) else "warn",
                    "title": f"컨텍스트 자동 압축 {len(compactions)}회 · 누적 축소 {max_dropped:,} 토큰",
                    "detail": (
                        f"컨텍스트 한도 도달로 이전 대화가 요약본으로 전환되었습니다"
                        f"(25분 내 연속 압축 {len(rapid)}회{gap_str}). 새 세션으로 이어받기를 권장합니다."
                    ),
                }
            )
        if large_outputs or bulk_dumps:
            out.append(
                {
                    "severity": "high" if len(large_outputs) >= 3 else "warn",
                    "title": f"대용량 도구 출력 {len(large_outputs)}건 · 일괄 덤프 명령 {len(bulk_dumps)}건",
                    "detail": "단일 명령에서 14KB 이상의 출력이 유입되어 컨텍스트 점유율을 빠르게 높였습니다.",
                }
            )
        if len(web_searches) >= 6 and file_writes and len(web_searches) > len(file_writes) * 3:
            samples = ", ".join(f'"{w["query"][:36]}"' for w in web_searches[-3:])
            out.append(
                {
                    "severity": "info",
                    "title": f"외부 웹 검색 빈도 높음 (검색 {len(web_searches)}회 / 파일 편집 {len(file_writes)}회)",
                    "detail": f"최근 검색어: {samples}",
                }
            )
        if reanchors:
            out.append(
                {
                    "severity": "warn",
                    "title": f"압축 직후 기준 문서 재열람 {len(reanchors)}회",
                    "detail": "컴팩션 직후 긴 인수인계 문서를 처음부터 다시 읽어 컨텍스트가 재소모되었습니다.",
                }
            )
        if rate_limits:
            out.append(
                {
                    "severity": "info",
                    "title": f"사용량 한도 도달 알림 {len(rate_limits)}회",
                    "detail": rate_limits[-1]["message"],
                }
            )
        if not out:
            out.append(
                {
                    "severity": "ok",
                    "title": "컨텍스트 급증 또는 연속 압축 이상 없음",
                    "detail": "도구 출력 크기와 컨텍스트 추이가 안정 범위 내에 있습니다.",
                }
            )
        return out

    def _build_prescription(
        self,
        rapid: list[dict[str, Any]],
        bulk_dumps: list[dict[str, Any]],
        large_outputs: list[dict[str, Any]],
        reanchors: list[dict[str, Any]],
    ) -> str:
        notes: list[str] = []
        if rapid or bulk_dumps or large_outputs:
            notes.append(
                "- 파일 전체 덤프(`cat`, 광범위 출력)를 피하고 필요한 함수·라인 범위만 지정해 조회하세요."
            )
        if reanchors:
            notes.append(
                "- 컨텍스트 압축 이후에는 긴 인수인계 문서를 처음부터 다시 읽지 말고 직전 요약에서 다음 단계만 이어 가세요."
            )
        if not notes:
            return ""
        return "[컨텍스트 운용 권고]\n" + "\n".join(notes)
