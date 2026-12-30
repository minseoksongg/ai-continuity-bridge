"""Incremental single-pass transcript ingestion for Claude, Antigravity, Codex, and Web Extension."""
from __future__ import annotations

import json
import pathlib
import re
import time
from typing import Any

from .db import ContinuityDB
from .paths import (
    BLOCKED_FILENAME_RE,
    extract_codex_cwd,
    mtime_to_iso,
    normalize_cwd,
    now_iso,
    scrub_secrets,
    strip_xml_wrappers,
)

_PERSISTED_OUT_RE = re.compile(
    r"Output too large \(([\d.]+)\s*(KB|MB)\)", re.IGNORECASE
)
_BULK_CAT_RE = re.compile(
    r"(\bfor\s+\w+\s+in\b.*\bcat\b|\bcat\b.*\*|\bhead\s+-c\s+1\d{4,})", re.IGNORECASE
)
_ANCHOR_DOC_RE = re.compile(
    r"(SESSION_HANDOVER|PLACEMENT\.md|AGENTS\.md|UNIVERSAL_AGENT_SAFEGUARD|PROBLEM_AND_GOALS)",
    re.IGNORECASE,
)


def extract_content_text(raw: Any) -> str:
    """Normalize string or block-list tool/message content without Python repr noise."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("text"):
                    parts.append(str(item["text"]))
                elif item.get("content"):
                    parts.append(extract_content_text(item["content"]))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(p for p in parts if p)
    if isinstance(raw, dict):
        if raw.get("text"):
            return str(raw["text"])
        return json.dumps(raw, ensure_ascii=False)
    return str(raw)


def read_incremental_jsonl(
    path: pathlib.Path,
    start_offset: int,
    start_line: int = 0,
) -> tuple[list[tuple[int, dict[str, Any]]], int, int]:
    """Read complete newline-terminated JSONL records, tracking byte_offset and 1-based line_no separately."""
    if BLOCKED_FILENAME_RE.search(path.name):
        return [], start_offset, start_line
    try:
        size = path.stat().st_size
    except OSError:
        return [], start_offset, start_line
    if size < start_offset:
        start_offset = 0
        start_line = 0
    if size == start_offset:
        return [], start_offset, start_line

    try:
        with open(path, "rb") as f:
            f.seek(start_offset)
            raw = f.read(size - start_offset)
    except OSError:
        return [], start_offset, start_line

    last_nl = raw.rfind(b"\n")
    if last_nl == -1:
        return [], start_offset, start_line

    complete_chunk = raw[: last_nl + 1]
    new_offset = start_offset + len(complete_chunk)
    records: list[tuple[int, dict[str, Any]]] = []
    cur_line = start_line
    for raw_line in complete_chunk.splitlines():
        cur_line += 1
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="replace"))
            if isinstance(obj, dict):
                records.append((cur_line, obj))
        except Exception:
            continue
    return records, new_offset, cur_line


class TranscriptIngestor:
    """Ingests local transcripts (Claude, Antigravity, Codex) and browser payloads into ContinuityDB."""

    def __init__(
        self,
        db: ContinuityDB,
        *,
        claude_dir: pathlib.Path | None = None,
        antigravity_brain_dir: pathlib.Path | None = None,
        codex_dir: pathlib.Path | None = None,
        max_sessions_per_source: int = 500,
    ) -> None:
        self.db = db
        home = pathlib.Path.home()
        self.claude_dir = claude_dir or (home / ".claude")
        self.antigravity_dir = antigravity_brain_dir or (
            home / ".gemini" / "antigravity" / "brain"
        )
        self.codex_dir = codex_dir or (home / ".codex" / "sessions")
        self.max_sessions = max_sessions_per_source

    def sync_all_local(self) -> dict[str, int]:
        return {
            "claude_local_turns": self._sync_claude_projects(),
            "antigravity_turns": self._sync_antigravity_brain(),
            "codex_turns": self._sync_codex_sessions(),
        }

    def ingest_browser_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_sid = str(body.get("session_id") or "").strip()
        source = str(body.get("source") or "browser-web").strip()
        if not raw_sid:
            raise ValueError("session_id is required")

        full_sid = raw_sid if ":" in raw_sid else f"{source}:{raw_sid}"
        self.db.upsert_session(
            session_id=full_sid,
            source=source,
            account_hint=scrub_secrets(str(body.get("account_hint") or "")),
            title=scrub_secrets(str(body.get("title") or full_sid))[:160],
            model=str(body.get("model") or ""),
            status=str(body.get("status") or "active"),
            url=str(body.get("url") or ""),
            updated_at=now_iso(),
            meta=body.get("meta") if isinstance(body.get("meta"), dict) else {},
        )

        clean_turns: list[dict[str, Any]] = []
        for idx, t in enumerate(body.get("turns") or []):
            if not isinstance(t, dict):
                continue
            content = scrub_secrets(str(t.get("content") or "")).strip()
            if not content:
                continue
            t_idx = int(t.get("turn_index", idx))
            clean_turns.append(
                {
                    "turn_index": t_idx,
                    "turn_uid": str(t.get("turn_uid") or f"b-{t_idx}"),
                    "role": str(t.get("role") or "user"),
                    "content": content,
                    "thinking": scrub_secrets(str(t.get("thinking") or "")),
                    "tool_calls": t.get("tool_calls") or [],
                    "files_touched": t.get("files_touched") or [],
                    "context_tokens": 0,
                    "line_no": t_idx + 1,
                    "timestamp": str(t.get("timestamp") or now_iso()),
                }
            )
        turns_upserted = self.db.upsert_turns_batch(full_sid, clean_turns)

        art_count = 0
        for a_idx, art in enumerate(body.get("artifacts") or []):
            if not isinstance(art, dict):
                continue
            acontent = scrub_secrets(str(art.get("content") or "")).strip()
            if not acontent:
                continue
            atitle = scrub_secrets(
                str(art.get("title") or f"Artifact-{a_idx + 1}")
            )[:120]
            akey = str(art.get("key") or atitle)
            self.db.upsert_artifact(
                artifact_id=f"{full_sid}:web:{akey}",
                session_id=full_sid,
                kind=str(art.get("kind") or f"{source}-artifact"),
                title=atitle,
                content=acontent,
                language=str(art.get("language") or "markdown"),
                path_or_url=str(body.get("url") or ""),
            )
            art_count += 1

        return {
            "session_id": full_sid,
            "turns_upserted": turns_upserted,
            "artifacts_upserted": art_count,
        }

    def _active_claude_map(self) -> dict[str, dict[str, Any]]:
        sdir = self.claude_dir / "sessions"
        out: dict[str, dict[str, Any]] = {}
        if not sdir.is_dir():
            return out
        for sf in sdir.glob("*.json"):
            if BLOCKED_FILENAME_RE.search(sf.name):
                continue
            try:
                data = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
                sid = data.get("sessionId")
                if sid:
                    out[str(sid)] = {
                        "name": str(data.get("name") or ""),
                        "status": str(data.get("status") or "idle"),
                        "cwd": str(data.get("cwd") or ""),
                        "entrypoint": str(data.get("entrypoint") or "claude-desktop"),
                    }
            except Exception:
                continue
        return out

    def _sync_claude_projects(self) -> int:
        pdir = self.claude_dir / "projects"
        if not pdir.is_dir():
            return 0
        active_map = self._active_claude_map()
        files = [
            jf
            for proj in pdir.iterdir()
            if proj.is_dir()
            for jf in proj.glob("*.jsonl")
            if not BLOCKED_FILENAME_RE.search(jf.name)
        ]
        files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)

        total_turns = 0
        proj_info: dict[pathlib.Path, tuple[str, str]] = {}
        for jf in files[: self.max_sessions]:
            raw_sid = jf.stem
            sid = f"claude-local:{raw_sid}"
            added, sess_cwd = self._ingest_claude_file(
                jf, sid, active_map.get(raw_sid, {})
            )
            total_turns += added
            if jf.parent not in proj_info or (sess_cwd and not proj_info[jf.parent][1]):
                proj_info[jf.parent] = (sid, sess_cwd)

        self._sync_claude_markdown_docs(proj_info)
        return total_turns

    def _ingest_claude_file(
        self, jf: pathlib.Path, session_id: str, active_info: dict[str, Any]
    ) -> tuple[int, str]:
        try:
            st = jf.stat()
        except OSError:
            return 0, ""

        title = active_info.get("name") or ""
        ct_file = jf.parent / jf.stem / "custom-title.json"
        if not title and ct_file.is_file():
            try:
                title = str(
                    json.loads(ct_file.read_text(encoding="utf-8", errors="replace")).get(
                        "customTitle"
                    )
                    or ""
                )
            except Exception:
                pass

        offset, saved_mtime_ns, next_idx, saved_lines = self.db.get_cursor(str(jf))
        if st.st_mtime_ns == saved_mtime_ns and offset == st.st_size:
            existing = self.db.get_session(session_id)
            known_cwd = (existing.get("cwd") if existing else "") or active_info.get("cwd") or ""
            if active_info:
                self.db.upsert_session(
                    session_id=session_id,
                    source="claude-local",
                    title=title,
                    cwd=known_cwd,
                    status=active_info.get("status") or "idle",
                    account_hint=active_info.get("entrypoint") or "claude-desktop",
                    updated_at=mtime_to_iso(st.st_mtime),
                    meta={"raw_file": str(jf), "raw_bytes": st.st_size},
                )
            return 0, known_cwd

        if offset > st.st_size:
            offset = 0
            next_idx = 0
            saved_lines = 0

        records, new_offset, new_lines = read_incremental_jsonl(jf, offset, saved_lines)

        cwd = active_info.get("cwd") or ""
        git_branch = ""
        model = ""
        first_snippet = ""
        turns: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        turns_since_compact = 999
        recent_user_texts: set[str] = set()

        for line_no, rec in records:
            rtype = rec.get("type")
            ts = str(rec.get("timestamp") or mtime_to_iso(st.st_mtime))
            if rtype == "api-request-route":
                continue
            if rtype == "custom-title" and rec.get("customTitle"):
                title = str(rec["customTitle"])
                continue
            if rec.get("cwd") and not cwd:
                cwd = str(rec["cwd"])
            if rec.get("gitBranch") and not git_branch:
                git_branch = str(rec["gitBranch"])

            # Recover mid-flight queued user commands typed while Claude was executing tools
            if rtype == "attachment":
                att = rec.get("attachment")
                if isinstance(att, dict) and att.get("type") == "queued_command":
                    q_prompt = str(att.get("prompt") or "").strip()
                    if (
                        q_prompt
                        and not q_prompt.startswith("<task-notification>")
                        and not q_prompt.startswith("/")
                    ):
                        clean_q = scrub_secrets(strip_xml_wrappers(q_prompt))
                        if clean_q and clean_q not in recent_user_texts:
                            recent_user_texts.add(clean_q)
                            uid = str(rec.get("uuid") or f"q-{line_no}")
                            turns.append(
                                {
                                    "turn_index": next_idx,
                                    "turn_uid": uid,
                                    "role": "user",
                                    "content": clean_q,
                                    "thinking": "",
                                    "tool_calls": [],
                                    "files_touched": [],
                                    "context_tokens": 0,
                                    "line_no": line_no,
                                    "timestamp": ts,
                                }
                            )
                            next_idx += 1
                            if not first_snippet:
                                first_snippet = clean_q[:80].replace("\n", " ")
                continue

            if rtype == "system" and rec.get("subtype") == "compact_boundary":
                cm = rec.get("compactMetadata") or {}
                events.append(
                    {
                        "event_uid": f"cmp-{line_no}",
                        "kind": "compaction",
                        "line_no": line_no,
                        "timestamp": ts,
                        "int_a": int(cm.get("preTokens") or 0),
                        "int_b": int(cm.get("postTokens") or 0),
                        "int_c": int(cm.get("cumulativeDroppedTokens") or 0),
                        "text_a": str(cm.get("trigger") or "auto"),
                    }
                )
                turns_since_compact = 0
                continue

            if rtype == "user":
                if rec.get("isMeta"):
                    continue
                next_idx, snip = self._parse_claude_user_record(
                    rec, line_no, ts, next_idx, turns, events, recent_user_texts
                )
                if snip and not first_snippet:
                    first_snippet = snip
                turns_since_compact += 1
            elif rtype == "assistant":
                next_idx, m_name = self._parse_claude_assistant_record(
                    rec, line_no, ts, next_idx, turns_since_compact, turns, events
                )
                if m_name:
                    model = m_name

        final_title = title or (
            (first_snippet or f"Claude ({jf.stem[:8]})") if offset == 0 else ""
        )
        self.db.upsert_session(
            session_id=session_id,
            source="claude-local",
            title=final_title,
            account_hint=active_info.get("entrypoint") or "claude-local",
            cwd=cwd,
            git_branch=git_branch,
            model=model,
            status=active_info.get("status") or "idle",
            updated_at=mtime_to_iso(st.st_mtime),
            meta={"raw_file": str(jf), "raw_bytes": st.st_size},
        )
        added = self.db.upsert_turns_batch(session_id, turns)
        self.db.upsert_audit_events_batch(session_id, events)
        self.db.set_cursor(str(jf), new_offset, st.st_mtime_ns, next_idx, new_lines)
        return added, normalize_cwd(cwd)

    def _parse_claude_user_record(
        self,
        rec: dict[str, Any],
        line_no: int,
        ts: str,
        next_idx: int,
        turns: list[dict[str, Any]],
        events: list[dict[str, Any]],
        recent_user_texts: set[str],
    ) -> tuple[int, str]:
        role = "summary" if rec.get("isCompactSummary") else "user"
        raw_content = (rec.get("message") or {}).get("content")
        uid = str(rec.get("uuid") or f"u-{line_no}")
        snippet = ""

        if isinstance(raw_content, str):
            clean = scrub_secrets(strip_xml_wrappers(raw_content))
            if clean:
                if role == "user":
                    if clean in recent_user_texts:
                        return next_idx, ""
                    recent_user_texts.add(clean)
                    snippet = clean[:80].replace("\n", " ")
                turns.append(
                    {
                        "turn_index": next_idx,
                        "turn_uid": uid,
                        "role": role,
                        "content": clean,
                        "thinking": "",
                        "tool_calls": [],
                        "files_touched": [],
                        "context_tokens": 0,
                        "line_no": line_no,
                        "timestamp": ts,
                    }
                )
                next_idx += 1
            return next_idx, snippet

        if isinstance(raw_content, list):
            utexts: list[str] = []
            err_summaries: list[str] = []
            for blk_i, blk in enumerate(raw_content):
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text" and blk.get("text"):
                    ct = strip_xml_wrappers(str(blk["text"]))
                    if ct:
                        utexts.append(ct)
                elif btype == "tool_result":
                    tr_str = extract_content_text(blk.get("content"))
                    m_big = _PERSISTED_OUT_RE.search(tr_str)
                    if m_big or len(tr_str) >= 14_000:
                        label = (
                            f"{m_big.group(1)} {m_big.group(2)} persisted"
                            if m_big
                            else f"{len(tr_str):,} chars inline"
                        )
                        events.append(
                            {
                                "event_uid": f"bomb-{line_no}-{blk_i}",
                                "kind": "context_bomb",
                                "line_no": line_no,
                                "timestamp": ts,
                                "int_a": len(tr_str),
                                "text_a": label,
                                "text_b": scrub_secrets(tr_str[:200].replace("\n", " ")),
                            }
                        )
                    if blk.get("is_error") and tr_str.strip():
                        err_summaries.append(tr_str.strip()[:500])

            if utexts:
                joined = scrub_secrets("\n\n".join(utexts))
                if role == "user":
                    if joined in recent_user_texts:
                        return next_idx, ""
                    recent_user_texts.add(joined)
                    snippet = joined[:80].replace("\n", " ")
                turns.append(
                    {
                        "turn_index": next_idx,
                        "turn_uid": uid,
                        "role": role,
                        "content": joined,
                        "thinking": "",
                        "tool_calls": [],
                        "files_touched": [],
                        "context_tokens": 0,
                        "line_no": line_no,
                        "timestamp": ts,
                    }
                )
                next_idx += 1
            elif err_summaries:
                turns.append(
                    {
                        "turn_index": next_idx,
                        "turn_uid": f"{uid}-err",
                        "role": "tool_summary",
                        "content": scrub_secrets("[도구 오류] " + "\n".join(err_summaries)),
                        "thinking": "",
                        "tool_calls": [],
                        "files_touched": [],
                        "context_tokens": 0,
                        "line_no": line_no,
                        "timestamp": ts,
                    }
                )
                next_idx += 1
        return next_idx, snippet

    def _parse_claude_assistant_record(
        self,
        rec: dict[str, Any],
        line_no: int,
        ts: str,
        next_idx: int,
        turns_since_compact: int,
        turns: list[dict[str, Any]],
        events: list[dict[str, Any]],
    ) -> tuple[int, str]:
        msg = rec.get("message") or {}
        model = str(msg.get("model") or "")
        blocks = msg.get("content")
        if not isinstance(blocks, list):
            return next_idx, ""

        usage = msg.get("usage") or {}
        ctx_tokens = int(usage.get("cache_read_input_tokens") or 0) + int(
            usage.get("input_tokens") or 0
        )
        uid = str(rec.get("uuid") or msg.get("id") or f"a-{line_no}")

        texts: list[str] = []
        thinks: list[str] = []
        tcalls: list[dict[str, Any]] = []
        files: list[str] = []

        for blk_i, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type")
            if bt == "text" and blk.get("text"):
                txt = scrub_secrets(str(blk["text"]))
                texts.append(txt)
                if model == "<synthetic>" or "5-hour limit" in txt or "hit your" in txt.lower():
                    events.append(
                        {
                            "event_uid": f"rl-{line_no}-{blk_i}",
                            "kind": "rate_limit",
                            "line_no": line_no,
                            "timestamp": ts,
                            "text_a": txt[:200],
                        }
                    )
            elif bt == "thinking" and blk.get("thinking"):
                thinks.append(scrub_secrets(str(blk["thinking"])))
            elif bt == "tool_use":
                tname = str(blk.get("name") or "tool")
                tinp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                fp = str(
                    tinp.get("file_path")
                    or tinp.get("path")
                    or tinp.get("notebook_path")
                    or ""
                )
                cmd = scrub_secrets(str(tinp.get("command") or ""))
                query = scrub_secrets(str(tinp.get("query") or ""))
                target_arg = (fp or query or cmd)[:180]
                tcalls.append({"name": tname, "target": scrub_secrets(target_arg)})

                if tname == "WebSearch":
                    events.append(
                        {
                            "event_uid": f"ws-{line_no}-{blk_i}",
                            "kind": "web_search",
                            "line_no": line_no,
                            "timestamp": ts,
                            "text_a": query[:220],
                        }
                    )
                elif fp and tname in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                    files.append(fp)
                    events.append(
                        {
                            "event_uid": f"fw-{line_no}-{blk_i}",
                            "kind": "file_write",
                            "line_no": line_no,
                            "timestamp": ts,
                            "text_a": tname,
                            "text_b": fp,
                        }
                    )
                elif tname in ("Bash", "PowerShell") and cmd:
                    if _BULK_CAT_RE.search(cmd):
                        events.append(
                            {
                                "event_uid": f"cat-{line_no}-{blk_i}",
                                "kind": "bulk_dump",
                                "line_no": line_no,
                                "timestamp": ts,
                                "text_a": cmd[:240],
                            }
                        )
                    if turns_since_compact <= 2 and _ANCHOR_DOC_RE.search(cmd):
                        events.append(
                            {
                                "event_uid": f"reanc-{line_no}-{blk_i}",
                                "kind": "post_compact_read",
                                "line_no": line_no,
                                "timestamp": ts,
                                "text_a": cmd[:180],
                            }
                        )
                elif tname == "Read" and turns_since_compact <= 2 and _ANCHOR_DOC_RE.search(fp):
                    events.append(
                        {
                            "event_uid": f"reanc-{line_no}-{blk_i}",
                            "kind": "post_compact_read",
                            "line_no": line_no,
                            "timestamp": ts,
                            "text_a": fp[:180],
                        }
                    )

        if texts or thinks or tcalls:
            visible = "\n\n".join(texts).strip()
            if not visible and tcalls:
                visible = "[도구 실행] " + ", ".join(
                    f"{tc['name']}({tc['target']})" if tc["target"] else tc["name"]
                    for tc in tcalls[:6]
                )
            turns.append(
                {
                    "turn_index": next_idx,
                    "turn_uid": uid,
                    "role": "assistant",
                    "content": visible,
                    "thinking": "\n\n".join(thinks)[:16000],
                    "tool_calls": tcalls,
                    "files_touched": files,
                    "context_tokens": ctx_tokens,
                    "line_no": line_no,
                    "timestamp": ts,
                }
            )
            next_idx += 1

        clean_model = "" if model == "<synthetic>" else model
        return next_idx, clean_model

    def _sync_claude_markdown_docs(
        self, proj_info: dict[pathlib.Path, tuple[str, str]]
    ) -> None:
        for proj_dir, (rep_sid, proj_cwd) in proj_info.items():
            mem_dir = proj_dir / "memory"
            if not mem_dir.is_dir():
                continue
            docs = sorted(
                mem_dir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True
            )[:16]
            for mf in docs:
                if BLOCKED_FILENAME_RE.search(mf.name):
                    continue
                try:
                    self.db.upsert_artifact(
                        artifact_id=f"claude-mem:{proj_dir.name}:{mf.name}",
                        session_id=rep_sid,
                        project_cwd=proj_cwd,
                        kind="claude-memory",
                        title=mf.name,
                        content=scrub_secrets(
                            mf.read_text(encoding="utf-8", errors="replace")
                        )[:90000],
                        path_or_url=str(mf),
                        updated_at=mtime_to_iso(mf.stat().st_mtime),
                    )
                except OSError:
                    continue

    def _load_antigravity_full_lines(self, full_path: pathlib.Path) -> dict[int, dict[str, Any]]:
        """Lazily load full records indexed by 1-based line number when truncated_fields occur."""
        out: dict[int, dict[str, Any]] = {}
        if not full_path.is_file():
            return out
        try:
            with open(full_path, "rb") as f:
                for line_idx, raw_line in enumerate(f, start=1):
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                        if isinstance(obj, dict):
                            out[line_idx] = obj
                    except Exception:
                        continue
        except OSError:
            pass
        return out

    def _sync_antigravity_brain(self) -> int:
        if not self.antigravity_dir.is_dir():
            return 0
        cdirs = [
            d
            for d in self.antigravity_dir.iterdir()
            if d.is_dir() and d.name != "tempmediaStorage"
        ]
        cdirs.sort(key=lambda d: d.stat().st_mtime if d.exists() else 0.0, reverse=True)

        total_turns = 0
        for cdir in cdirs[: self.max_sessions]:
            sid = f"antigravity:{cdir.name}"
            tf = cdir / ".system_generated" / "logs" / "transcript.jsonl"
            if tf.is_file():
                total_turns += self._ingest_antigravity_file(cdir, tf, sid)
            for md_file in cdir.glob("*.md"):
                if BLOCKED_FILENAME_RE.search(md_file.name):
                    continue
                try:
                    self.db.upsert_artifact(
                        artifact_id=f"{sid}:art:{md_file.name}",
                        session_id=sid,
                        kind="antigravity-artifact",
                        title=md_file.name,
                        content=scrub_secrets(
                            md_file.read_text(encoding="utf-8", errors="replace")
                        )[:120000],
                        path_or_url=str(md_file),
                        updated_at=mtime_to_iso(md_file.stat().st_mtime),
                    )
                except OSError:
                    continue
        return total_turns

    def _ingest_antigravity_file(
        self, cdir: pathlib.Path, tf: pathlib.Path, session_id: str
    ) -> int:
        try:
            st = tf.stat()
        except OSError:
            return 0

        is_recent = (time.time() - st.st_mtime) < 900.0
        status = "active" if is_recent else "idle"

        offset, saved_mtime_ns, next_idx, saved_lines = self.db.get_cursor(str(tf))
        if st.st_mtime_ns == saved_mtime_ns and offset == st.st_size:
            existing = self.db.get_session(session_id)
            if existing and existing.get("status") != status:
                self.db.upsert_session(
                    session_id=session_id,
                    source="antigravity",
                    status=status,
                    updated_at=mtime_to_iso(st.st_mtime),
                )
            return 0

        if offset > st.st_size:
            offset = 0
            next_idx = 0
            saved_lines = 0

        records, new_offset, new_lines = read_incremental_jsonl(tf, offset, saved_lines)
        full_tf = tf.with_name("transcript_full.jsonl")
        full_map: dict[int, dict[str, Any]] | None = None

        model = ""
        first_title = ""
        inferred_cwd = ""
        turns: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []

        for line_no, rec in records:
            if rec.get("truncated_fields"):
                events.append(
                    {
                        "event_uid": f"trunc-{line_no}",
                        "kind": "context_bomb",
                        "line_no": line_no,
                        "timestamp": str(rec.get("created_at") or mtime_to_iso(st.st_mtime)),
                        "text_a": "truncated_fields",
                        "text_b": str(rec.get("truncated_fields"))[:160],
                    }
                )
                if full_map is None:
                    full_map = self._load_antigravity_full_lines(full_tf)
                if line_no in full_map:
                    rec = full_map[line_no]

            src = rec.get("source")
            rtype = rec.get("type")
            step_idx = int(rec.get("step_index", line_no))
            ts = str(rec.get("created_at") or mtime_to_iso(st.st_mtime))

            if src == "SYSTEM" and rtype == "ERROR_MESSAGE":
                err_txt = scrub_secrets(str(rec.get("content") or rec.get("message") or "")).strip()
                if err_txt:
                    turns.append(
                        {
                            "turn_index": next_idx,
                            "turn_uid": f"sys-err-{line_no}",
                            "role": "tool_summary",
                            "content": f"[시스템 오류] {err_txt[:600]}",
                            "thinking": "",
                            "tool_calls": [],
                            "files_touched": [],
                            "context_tokens": 0,
                            "line_no": line_no,
                            "timestamp": ts,
                        }
                    )
                    next_idx += 1
                continue

            if src == "USER_EXPLICIT" and rtype == "USER_INPUT":
                clean = scrub_secrets(strip_xml_wrappers(str(rec.get("content") or "")))
                if clean:
                    if not first_title:
                        first_title = clean[:75].replace("\n", " ")
                    turns.append(
                        {
                            "turn_index": next_idx,
                            "turn_uid": f"step-{step_idx}-u-{line_no}",
                            "role": "user",
                            "content": clean,
                            "thinking": "",
                            "tool_calls": [],
                            "files_touched": [],
                            "context_tokens": 0,
                            "line_no": line_no,
                            "timestamp": ts,
                        }
                    )
                    next_idx += 1

            elif src == "MODEL" and rtype in ("PLANNER_RESPONSE", "GENERIC"):
                if rec.get("model"):
                    model = str(rec["model"])
                ctx_tok = int(rec.get("input_tokens") or 0) + int(
                    rec.get("cache_read_tokens") or 0
                )
                visible = scrub_secrets(str(rec.get("content") or "")).strip()
                thinking = scrub_secrets(str(rec.get("thinking") or ""))[:16000]
                tcalls: list[dict[str, Any]] = []
                files: list[str] = []

                for tc_i, tc in enumerate(rec.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    target = str(
                        targs.get("Path")
                        or targs.get("query")
                        or targs.get("CommandLine")
                        or targs.get("focus")
                        or targs.get("toolSummary")
                        or ""
                    )[:180]
                    tcalls.append({"name": tname, "target": scrub_secrets(target)})
                    if not inferred_cwd and targs.get("Path"):
                        p_str = str(targs["Path"]).replace("/", "\\")
                        m_cwd = re.match(r"^([A-Za-z]:\\Dev\\[^\\]+)", p_str, re.IGNORECASE)
                        if m_cwd:
                            inferred_cwd = m_cwd.group(1)

                    if tname == "search_web":
                        events.append(
                            {
                                "event_uid": f"ws-{line_no}-{tc_i}",
                                "kind": "web_search",
                                "line_no": line_no,
                                "timestamp": ts,
                                "text_a": scrub_secrets(str(targs.get("query") or ""))[:220],
                            }
                        )
                    elif targs.get("Path") and tname in ("write_file", "edit_file"):
                        fp = str(targs["Path"])
                        files.append(fp)
                        events.append(
                            {
                                "event_uid": f"fw-{line_no}-{tc_i}",
                                "kind": "file_write",
                                "line_no": line_no,
                                "timestamp": ts,
                                "text_a": tname,
                                "text_b": fp,
                            }
                        )

                if visible or thinking or tcalls:
                    if not visible and tcalls:
                        visible = "[도구 호출] " + ", ".join(
                            f"{t['name']}({t['target']})" if t["target"] else t["name"]
                            for t in tcalls[:6]
                        )
                    turns.append(
                        {
                            "turn_index": next_idx,
                            "turn_uid": f"step-{step_idx}-m-{line_no}",
                            "role": "assistant",
                            "content": visible,
                            "thinking": thinking,
                            "tool_calls": tcalls,
                            "files_touched": files,
                            "context_tokens": ctx_tok,
                            "line_no": line_no,
                            "timestamp": ts,
                        }
                    )
                    next_idx += 1

        ag_title = (
            (first_title or f"Antigravity ({cdir.name[:8]})") if offset == 0 else ""
        )
        self.db.upsert_session(
            session_id=session_id,
            source="antigravity",
            title=ag_title,
            account_hint="antigravity-local",
            cwd=inferred_cwd,
            model=model,
            status=status,
            updated_at=mtime_to_iso(st.st_mtime),
            meta={
                "raw_file": str(full_tf if full_tf.is_file() else tf),
                "raw_bytes": full_tf.stat().st_size if full_tf.is_file() else st.st_size,
            },
        )
        added = self.db.upsert_turns_batch(session_id, turns)
        self.db.upsert_audit_events_batch(session_id, events)
        self.db.set_cursor(str(tf), new_offset, st.st_mtime_ns, next_idx, new_lines)
        return added

    def _sync_codex_sessions(self) -> int:
        if not self.codex_dir.is_dir():
            return 0
        files = [
            jf
            for jf in self.codex_dir.rglob("*.jsonl")
            if not BLOCKED_FILENAME_RE.search(jf.name)
        ]
        files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        total = 0
        for jf in files[: self.max_sessions]:
            total += self._ingest_codex_file(jf)
        return total

    def _ingest_codex_file(self, jf: pathlib.Path) -> int:
        try:
            st = jf.stat()
        except OSError:
            return 0
        offset, saved_mtime_ns, next_idx, saved_lines = self.db.get_cursor(str(jf))
        if st.st_mtime_ns == saved_mtime_ns and offset == st.st_size:
            return 0
        if offset > st.st_size:
            offset = 0
            next_idx = 0
            saved_lines = 0

        records, new_offset, new_lines = read_incremental_jsonl(jf, offset, saved_lines)
        sid = f"codex-local:{jf.stem}"
        cwd = ""
        first_title = ""
        turns: list[dict[str, Any]] = []
        for line_no, rec in records:
            ts = str(rec.get("timestamp") or mtime_to_iso(st.st_mtime))
            if rec.get("cwd") and not cwd:
                cwd = str(rec["cwd"])
            role = str(rec.get("role") or (rec.get("payload") or {}).get("role") or "")
            if role in ("user", "assistant"):
                raw_txt = extract_content_text(
                    rec.get("content") or (rec.get("payload") or {}).get("content")
                )
                if not cwd:
                    inferred = extract_codex_cwd(raw_txt)
                    if inferred:
                        cwd = inferred
                txt = scrub_secrets(strip_xml_wrappers(raw_txt)).strip()
                if txt:
                    if role == "user" and not first_title:
                        first_title = txt[:75].replace("\n", " ")
                    turns.append(
                        {
                            "turn_index": next_idx,
                            "turn_uid": f"cx-{line_no}",
                            "role": role,
                            "content": txt,
                            "thinking": "",
                            "tool_calls": [],
                            "files_touched": [],
                            "context_tokens": 0,
                            "line_no": line_no,
                            "timestamp": ts,
                        }
                    )
                    next_idx += 1

        if turns or offset == 0:
            cx_title = (first_title or f"Codex ({jf.stem[:8]})") if offset == 0 else ""
            self.db.upsert_session(
                session_id=sid,
                source="codex-local",
                title=cx_title,
                account_hint="codex-cli",
                cwd=cwd,
                status="idle",
                updated_at=mtime_to_iso(st.st_mtime),
                meta={"raw_file": str(jf), "raw_bytes": st.st_size},
            )
        added = self.db.upsert_turns_batch(sid, turns)
        self.db.set_cursor(str(jf), new_offset, st.st_mtime_ns, next_idx, new_lines)
        return added
