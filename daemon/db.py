"""SQLite WAL storage with 2-tier Episode/Turn grouping and 4-way RRF Hybrid Semantic Search."""
from __future__ import annotations

import json
import pathlib
import re
import sqlite3
import threading
from typing import Any

from .paths import default_db_path, load_config, normalize_cwd, now_iso
from .semantic import (
    LOCAL_EMBED_DIM,
    build_highlighted_snippet,
    build_index_terms_blob,
    compute_local_semantic_vector,
    compute_neural_vector,
    cosine_rank_vectors,
    parse_search_query,
)

DEFAULT_DB_PATH = default_db_path()
SCHEMA_VERSION = 3

_TOOL_PREFIX_RE = re.compile(r"^\[도구 (?:실행|호출)\]")


def is_tool_only_content(role: str, content: str) -> bool:
    if role != "assistant":
        return False
    stripped = (content or "").strip()
    return not stripped or bool(_TOOL_PREFIX_RE.match(stripped))


class ContinuityDB:
    def __init__(self, db_path: pathlib.Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = pathlib.Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.RLock()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self.db_path), timeout=12.0, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=6000;")
            self._local.conn = conn
        return conn

    def _ensure_column(self, conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
        existing = {
            r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl};")

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    account_hint TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    cwd TEXT DEFAULT '',
                    git_branch TEXT DEFAULT '',
                    model TEXT DEFAULT '',
                    status TEXT DEFAULT 'idle',
                    url TEXT DEFAULT '',
                    turn_count INTEGER DEFAULT 0,
                    episode_count INTEGER DEFAULT 0,
                    tool_step_count INTEGER DEFAULT 0,
                    peak_context_tokens INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    meta_json TEXT DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);

                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    turn_index INTEGER NOT NULL,
                    turn_uid TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    thinking TEXT DEFAULT '',
                    tool_calls_json TEXT DEFAULT '[]',
                    files_touched_json TEXT DEFAULT '[]',
                    context_tokens INTEGER DEFAULT 0,
                    line_no INTEGER DEFAULT 0,
                    timestamp TEXT NOT NULL,
                    UNIQUE(session_id, turn_uid)
                );
                CREATE INDEX IF NOT EXISTS idx_turns_session_idx ON turns(session_id, turn_index ASC);

                CREATE TABLE IF NOT EXISTS episodes (
                    episode_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    episode_index INTEGER NOT NULL,
                    start_turn_index INTEGER NOT NULL,
                    end_turn_index INTEGER NOT NULL,
                    user_content TEXT DEFAULT '',
                    assistant_content TEXT DEFAULT '',
                    thinking_preview TEXT DEFAULT '',
                    thinking_chars INTEGER DEFAULT 0,
                    tool_step_count INTEGER DEFAULT 0,
                    tool_summary_json TEXT DEFAULT '[]',
                    tool_errors_json TEXT DEFAULT '[]',
                    files_touched_json TEXT DEFAULT '[]',
                    peak_context_tokens INTEGER DEFAULT 0,
                    is_compaction INTEGER DEFAULT 0,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    UNIQUE(session_id, episode_index)
                );
                CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id, episode_index ASC);

                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    project_cwd TEXT DEFAULT '',
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    language TEXT DEFAULT 'markdown',
                    path_or_url TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_session ON artifacts(session_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    project_cwd TEXT DEFAULT '',
                    category TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT DEFAULT 'active',
                    superseded_by INTEGER DEFAULT NULL,
                    source_turn_index INTEGER DEFAULT NULL,
                    superseded_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_decisions_session ON decisions(session_id, id ASC);

                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    event_uid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    line_no INTEGER DEFAULT 0,
                    timestamp TEXT DEFAULT '',
                    int_a INTEGER DEFAULT 0,
                    int_b INTEGER DEFAULT 0,
                    int_c INTEGER DEFAULT 0,
                    text_a TEXT DEFAULT '',
                    text_b TEXT DEFAULT '',
                    UNIQUE(session_id, event_uid)
                );
                CREATE INDEX IF NOT EXISTS idx_audit_session_kind ON audit_events(session_id, kind, line_no ASC);

                CREATE TABLE IF NOT EXISTS sync_cursors (
                    file_path TEXT PRIMARY KEY,
                    byte_offset INTEGER DEFAULT 0,
                    mtime_ns INTEGER DEFAULT 0,
                    next_turn_index INTEGER DEFAULT 0,
                    line_count INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS search_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_key TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    project_cwd TEXT DEFAULT '',
                    doc_kind TEXT NOT NULL,
                    ref_id TEXT DEFAULT '',
                    episode_index INTEGER DEFAULT -1,
                    turn_start INTEGER DEFAULT 0,
                    turn_end INTEGER DEFAULT 0,
                    title TEXT DEFAULT '',
                    body TEXT NOT NULL,
                    normalized_terms TEXT NOT NULL,
                    files_text TEXT DEFAULT '',
                    timestamp TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_search_docs_session ON search_docs(session_id, doc_kind);

                CREATE VIRTUAL TABLE IF NOT EXISTS search_fts_lex USING fts5(
                    title,
                    normalized_terms,
                    body,
                    files_text,
                    tokenize='unicode61'
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS search_fts_tri USING fts5(
                    title,
                    body,
                    files_text,
                    tokenize='trigram'
                );

                CREATE TABLE IF NOT EXISTS search_vectors (
                    doc_key TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    project_cwd TEXT DEFAULT '',
                    doc_kind TEXT NOT NULL,
                    model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vec BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_search_vectors_model ON search_vectors(model, session_id);
                """
            )

            self._ensure_column(conn, "sessions", "episode_count", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "sessions", "tool_step_count", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "sessions", "peak_context_tokens", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "turns", "context_tokens", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "turns", "line_no", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "artifacts", "project_cwd", "TEXT DEFAULT ''")
            self._ensure_column(conn, "decisions", "project_cwd", "TEXT DEFAULT ''")
            self._ensure_column(conn, "decisions", "superseded_at", "TEXT DEFAULT ''")
            self._ensure_column(conn, "sync_cursors", "line_count", "INTEGER DEFAULT 0")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_cwd ON sessions(cwd);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_cwd ON artifacts(project_cwd, updated_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_decisions_cwd ON decisions(project_cwd, id ASC);")

            cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            need_rebuild = cur_ver < SCHEMA_VERSION
            if need_rebuild:
                # Reset file cursors so incremental readers re-ingest with true line numbers and queued messages
                conn.execute("DELETE FROM sync_cursors;")
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                conn.commit()
                self.rebuild_all_derived()
            else:
                conn.commit()

    def rebuild_all_derived(self) -> None:
        """Rebuild episodes and unified search indexes for all existing sessions, artifacts, and decisions."""
        with self._lock:
            conn = self._conn()
            sids = [
                str(r["session_id"])
                for r in conn.execute("SELECT session_id FROM sessions").fetchall()
            ]
            for sid in sids:
                self.rebuild_session_episodes(sid)
            for row in conn.execute("SELECT * FROM artifacts").fetchall():
                self._index_artifact_row(dict(row))
            for row in conn.execute("SELECT * FROM decisions").fetchall():
                self._index_decision_row(dict(row))
            conn.commit()

    def upsert_session(
        self,
        *,
        session_id: str,
        source: str,
        title: str = "",
        account_hint: str = "",
        cwd: str = "",
        git_branch: str = "",
        model: str = "",
        status: str = "idle",
        url: str = "",
        updated_at: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        ts = updated_at or now_iso()
        norm_cwd = normalize_cwd(cwd)
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._lock:
            conn = self._conn()
            exists = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, source, account_hint, title, cwd, git_branch,
                        model, status, url, turn_count, episode_count, tool_step_count,
                        peak_context_tokens, created_at, updated_at, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?)
                    """,
                    (
                        session_id,
                        source,
                        account_hint,
                        title or session_id,
                        norm_cwd,
                        git_branch,
                        model,
                        status,
                        url,
                        ts,
                        ts,
                        meta_json,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE sessions SET
                        source = ?,
                        account_hint = CASE WHEN ? != '' THEN ? ELSE account_hint END,
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        cwd = CASE WHEN ? != '' THEN ? ELSE cwd END,
                        git_branch = CASE WHEN ? != '' THEN ? ELSE git_branch END,
                        model = CASE WHEN ? != '' THEN ? ELSE model END,
                        status = ?,
                        url = CASE WHEN ? != '' THEN ? ELSE url END,
                        updated_at = CASE WHEN ? > updated_at THEN ? ELSE updated_at END,
                        meta_json = CASE WHEN ? != '{}' THEN ? ELSE meta_json END
                    WHERE session_id = ?
                    """,
                    (
                        source,
                        account_hint,
                        account_hint,
                        title,
                        title,
                        norm_cwd,
                        norm_cwd,
                        git_branch,
                        git_branch,
                        model,
                        model,
                        status,
                        url,
                        url,
                        ts,
                        ts,
                        meta_json,
                        meta_json,
                        session_id,
                    ),
                )
            conn.commit()

    def upsert_turns_batch(
        self, session_id: str, turns: list[dict[str, Any]]
    ) -> int:
        if not turns:
            return 0
        with self._lock:
            conn = self._conn()
            for t in turns:
                conn.execute(
                    """
                    INSERT INTO turns (
                        session_id, turn_index, turn_uid, role, content, thinking,
                        tool_calls_json, files_touched_json, context_tokens, line_no, timestamp
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, turn_uid) DO UPDATE SET
                        turn_index = excluded.turn_index,
                        content = CASE WHEN length(excluded.content) >= length(turns.content)
                            THEN excluded.content ELSE turns.content END,
                        thinking = CASE WHEN length(excluded.thinking) >= length(turns.thinking)
                            THEN excluded.thinking ELSE turns.thinking END,
                        tool_calls_json = CASE WHEN excluded.tool_calls_json != '[]'
                            THEN excluded.tool_calls_json ELSE turns.tool_calls_json END,
                        files_touched_json = CASE WHEN excluded.files_touched_json != '[]'
                            THEN excluded.files_touched_json ELSE turns.files_touched_json END,
                        context_tokens = CASE WHEN excluded.context_tokens > turns.context_tokens
                            THEN excluded.context_tokens ELSE turns.context_tokens END,
                        line_no = CASE WHEN excluded.line_no > 0 THEN excluded.line_no ELSE turns.line_no END,
                        timestamp = excluded.timestamp
                    """,
                    (
                        session_id,
                        int(t["turn_index"]),
                        str(t["turn_uid"]),
                        str(t["role"]),
                        str(t.get("content") or ""),
                        str(t.get("thinking") or ""),
                        json.dumps(t.get("tool_calls") or [], ensure_ascii=False),
                        json.dumps(t.get("files_touched") or [], ensure_ascii=False),
                        int(t.get("context_tokens") or 0),
                        int(t.get("line_no") or 0),
                        str(t.get("timestamp") or now_iso()),
                    ),
                )
            self.rebuild_session_episodes(session_id)
            conn.commit()
        return len(turns)

    def rebuild_session_episodes(self, session_id: str) -> int:
        """Fold granular turns into human-readable conversational episodes and update search index."""
        with self._lock:
            conn = self._conn()
            sess = conn.execute(
                "SELECT title, cwd FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            sess_title = str(sess["title"]) if sess else session_id
            project_cwd = str(sess["cwd"] or "") if sess else ""

            rows = conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY turn_index ASC, id ASC",
                (session_id,),
            ).fetchall()

            episodes: list[dict[str, Any]] = []
            cur: dict[str, Any] | None = None
            total_tool_steps = 0
            session_peak_ctx = 0

            def flush_cur() -> None:
                nonlocal cur
                if cur is None:
                    return
                cur["episode_index"] = len(episodes)
                cur["episode_id"] = f"{session_id}:ep:{cur['episode_index']}"
                episodes.append(cur)
                cur = None

            for r in rows:
                role = str(r["role"])
                t_idx = int(r["turn_index"])
                content = str(r["content"] or "").strip()
                thinking = str(r["thinking"] or "").strip()
                tcalls = json.loads(r["tool_calls_json"] or "[]")
                files = json.loads(r["files_touched_json"] or "[]")
                ctx_tok = int(r["context_tokens"] or 0)
                ts = str(r["timestamp"] or now_iso())
                if ctx_tok > session_peak_ctx:
                    session_peak_ctx = ctx_tok

                if role == "summary":
                    flush_cur()
                    episodes.append(
                        {
                            "episode_id": f"{session_id}:ep:{len(episodes)}",
                            "episode_index": len(episodes),
                            "start_turn_index": t_idx,
                            "end_turn_index": t_idx,
                            "user_content": "",
                            "assistant_content": content,
                            "thinking_preview": "",
                            "thinking_chars": 0,
                            "tool_step_count": 0,
                            "tool_map": {},
                            "tool_errors": [],
                            "files_touched": [],
                            "peak_context_tokens": ctx_tok,
                            "is_compaction": 1,
                            "started_at": ts,
                            "ended_at": ts,
                        }
                    )
                    continue

                if role == "user":
                    # Merge consecutive user steering messages only if assistant hasn't acted yet
                    if (
                        cur is not None
                        and not cur["assistant_parts"]
                        and cur["tool_step_count"] == 0
                        and cur["thinking_chars"] == 0
                    ):
                        if content and content not in cur["user_parts"]:
                            cur["user_parts"].append(content)
                        cur["end_turn_index"] = t_idx
                        cur["ended_at"] = ts
                    else:
                        flush_cur()
                        cur = {
                            "start_turn_index": t_idx,
                            "end_turn_index": t_idx,
                            "user_parts": [content] if content else [],
                            "assistant_parts": [],
                            "thinking_parts": [],
                            "thinking_chars": 0,
                            "tool_step_count": 0,
                            "tool_map": {},
                            "tool_errors": [],
                            "files_touched": [],
                            "peak_context_tokens": ctx_tok,
                            "is_compaction": 0,
                            "started_at": ts,
                            "ended_at": ts,
                        }
                    continue

                if cur is None:
                    cur = {
                        "start_turn_index": t_idx,
                        "end_turn_index": t_idx,
                        "user_parts": [],
                        "assistant_parts": [],
                        "thinking_parts": [],
                        "thinking_chars": 0,
                        "tool_step_count": 0,
                        "tool_map": {},
                        "tool_errors": [],
                        "files_touched": [],
                        "peak_context_tokens": ctx_tok,
                        "is_compaction": 0,
                        "started_at": ts,
                        "ended_at": ts,
                    }

                cur["end_turn_index"] = t_idx
                cur["ended_at"] = ts
                if ctx_tok > cur["peak_context_tokens"]:
                    cur["peak_context_tokens"] = ctx_tok

                if role == "tool_summary":
                    if content:
                        cur["tool_errors"].append(content[:360])
                    continue

                if thinking:
                    cur["thinking_chars"] += len(thinking)
                    if len(cur["thinking_parts"]) < 3:
                        cur["thinking_parts"].append(thinking[:1200])

                if tcalls:
                    cur["tool_step_count"] += len(tcalls)
                    total_tool_steps += len(tcalls)
                    tmap: dict[str, dict[str, Any]] = cur["tool_map"]
                    for tc in tcalls:
                        tname = str(tc.get("name") or "tool")
                        targ = str(tc.get("target") or "").strip()
                        slot = tmap.setdefault(tname, {"name": tname, "count": 0, "targets": []})
                        slot["count"] += 1
                        if targ and targ not in slot["targets"] and len(slot["targets"]) < 4:
                            slot["targets"].append(targ)
                elif is_tool_only_content(role, content):
                    cur["tool_step_count"] += 1
                    total_tool_steps += 1

                for fp in files:
                    if fp and fp not in cur["files_touched"]:
                        cur["files_touched"].append(fp)

                if content and not is_tool_only_content(role, content):
                    cur["assistant_parts"].append(content)

            flush_cur()

            conn.execute("DELETE FROM episodes WHERE session_id = ?", (session_id,))
            self._delete_search_docs_by_prefix(conn, session_id, doc_kind="episode")

            cfg = load_config()
            for ep in episodes:
                user_txt = (
                    ep["user_content"]
                    if "user_content" in ep
                    else "\n\n".join(ep["user_parts"]).strip()
                )
                asst_txt = (
                    ep["assistant_content"]
                    if "assistant_content" in ep
                    else "\n\n".join(ep["assistant_parts"]).strip()
                )
                think_prev = (
                    ep["thinking_preview"]
                    if "thinking_preview" in ep
                    else "\n---\n".join(ep["thinking_parts"])[:2400]
                )
                tool_summary = list(ep.get("tool_map", {}).values())
                tool_errors = ep.get("tool_errors", [])
                files_touched = ep.get("files_touched", [])

                conn.execute(
                    """
                    INSERT INTO episodes (
                        episode_id, session_id, episode_index, start_turn_index, end_turn_index,
                        user_content, assistant_content, thinking_preview, thinking_chars,
                        tool_step_count, tool_summary_json, tool_errors_json, files_touched_json,
                        peak_context_tokens, is_compaction, started_at, ended_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ep["episode_id"],
                        session_id,
                        int(ep["episode_index"]),
                        int(ep["start_turn_index"]),
                        int(ep["end_turn_index"]),
                        user_txt,
                        asst_txt,
                        think_prev,
                        int(ep["thinking_chars"]),
                        int(ep["tool_step_count"]),
                        json.dumps(tool_summary, ensure_ascii=False),
                        json.dumps(tool_errors, ensure_ascii=False),
                        json.dumps(files_touched, ensure_ascii=False),
                        int(ep["peak_context_tokens"]),
                        int(ep["is_compaction"]),
                        ep["started_at"],
                        ep["ended_at"],
                    ),
                )

                body_parts = [p for p in (user_txt, asst_txt, think_prev, "\n".join(tool_errors)) if p]
                combined_body = "\n\n".join(body_parts).strip()
                if combined_body:
                    ep_title = (
                        f"[컴팩션 요약] {sess_title}"
                        if ep["is_compaction"]
                        else (user_txt[:90].replace("\n", " ") or sess_title)
                    )
                    self._upsert_search_doc(
                        conn,
                        doc_key=ep["episode_id"],
                        session_id=session_id,
                        project_cwd=project_cwd,
                        doc_kind="episode",
                        ref_id=ep["episode_id"],
                        episode_index=int(ep["episode_index"]),
                        turn_start=int(ep["start_turn_index"]),
                        turn_end=int(ep["end_turn_index"]),
                        title=ep_title,
                        body=combined_body[:30000],
                        files=files_touched,
                        timestamp=ep["ended_at"],
                        cfg=cfg,
                    )

            max_ts = rows[-1]["timestamp"] if rows else now_iso()
            conn.execute(
                """
                UPDATE sessions
                SET turn_count = ?,
                    episode_count = ?,
                    tool_step_count = ?,
                    peak_context_tokens = CASE WHEN ? > peak_context_tokens THEN ? ELSE peak_context_tokens END,
                    updated_at = CASE WHEN ? > updated_at THEN ? ELSE updated_at END
                WHERE session_id = ?
                """,
                (
                    len(rows),
                    len(episodes),
                    total_tool_steps,
                    session_peak_ctx,
                    session_peak_ctx,
                    max_ts,
                    max_ts,
                    session_id,
                ),
            )
            return len(episodes)

    def _delete_search_docs_by_prefix(
        self, conn: sqlite3.Connection, session_id: str, *, doc_kind: str
    ) -> None:
        old_rows = conn.execute(
            "SELECT id, doc_key FROM search_docs WHERE session_id = ? AND doc_kind = ?",
            (session_id, doc_kind),
        ).fetchall()
        for r in old_rows:
            rid = int(r["id"])
            conn.execute("DELETE FROM search_fts_lex WHERE rowid = ?", (rid,))
            conn.execute("DELETE FROM search_fts_tri WHERE rowid = ?", (rid,))
            conn.execute("DELETE FROM search_vectors WHERE doc_key = ?", (str(r["doc_key"]),))
        conn.execute(
            "DELETE FROM search_docs WHERE session_id = ? AND doc_kind = ?",
            (session_id, doc_kind),
        )

    def _upsert_search_doc(
        self,
        conn: sqlite3.Connection,
        *,
        doc_key: str,
        session_id: str,
        project_cwd: str,
        doc_kind: str,
        ref_id: str,
        episode_index: int,
        turn_start: int,
        turn_end: int,
        title: str,
        body: str,
        files: list[str],
        timestamp: str,
        cfg: dict[str, Any] | None = None,
    ) -> None:
        old = conn.execute(
            "SELECT id FROM search_docs WHERE doc_key = ?", (doc_key,)
        ).fetchone()
        if old is not None:
            oid = int(old["id"])
            conn.execute("DELETE FROM search_fts_lex WHERE rowid = ?", (oid,))
            conn.execute("DELETE FROM search_fts_tri WHERE rowid = ?", (oid,))
            conn.execute("DELETE FROM search_docs WHERE id = ?", (oid,))

        files_text = " ".join(files)
        norm_terms = build_index_terms_blob(f"{title}\n{body}", files)
        cur = conn.execute(
            """
            INSERT INTO search_docs (
                doc_key, session_id, project_cwd, doc_kind, ref_id,
                episode_index, turn_start, turn_end, title, body,
                normalized_terms, files_text, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_key,
                session_id,
                project_cwd,
                doc_kind,
                ref_id,
                episode_index,
                turn_start,
                turn_end,
                title,
                body,
                norm_terms,
                files_text,
                timestamp,
            ),
        )
        rowid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO search_fts_lex(rowid, title, normalized_terms, body, files_text) VALUES (?, ?, ?, ?, ?)",
            (rowid, title, norm_terms, body, files_text),
        )
        conn.execute(
            "INSERT INTO search_fts_tri(rowid, title, body, files_text) VALUES (?, ?, ?, ?)",
            (rowid, title, body, files_text),
        )

        # Always compute local 256-dim vector for instant offline semantic retrieval;
        # if external neural provider is active and reachable, store neural vector instead.
        active_cfg = cfg or load_config()
        neural = (
            compute_neural_vector(f"{title}\n{body}", active_cfg)
            if active_cfg.get("embed_provider", "local") != "local"
            else None
        )
        if neural is not None:
            v_model, v_dim, v_blob = neural
        else:
            v_model = "local-subword-256"
            v_dim = LOCAL_EMBED_DIM
            v_blob = compute_local_semantic_vector(body, title=title, files=files)

        conn.execute(
            """
            INSERT INTO search_vectors (doc_key, session_id, project_cwd, doc_kind, model, dim, vec)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_key) DO UPDATE SET
                session_id = excluded.session_id,
                project_cwd = excluded.project_cwd,
                doc_kind = excluded.doc_kind,
                model = excluded.model,
                dim = excluded.dim,
                vec = excluded.vec
            """,
            (doc_key, session_id, project_cwd, doc_kind, v_model, v_dim, v_blob),
        )

    def _index_artifact_row(self, art: dict[str, Any]) -> None:
        conn = self._conn()
        doc_key = f"art:{art['artifact_id']}"
        self._upsert_search_doc(
            conn,
            doc_key=doc_key,
            session_id=str(art["session_id"]),
            project_cwd=str(art.get("project_cwd") or ""),
            doc_kind="artifact",
            ref_id=str(art["artifact_id"]),
            episode_index=-1,
            turn_start=0,
            turn_end=0,
            title=f"[{art['kind']}] {art['title']}",
            body=str(art["content"] or "")[:30000],
            files=[str(art["path_or_url"])] if art.get("path_or_url") else [],
            timestamp=str(art.get("updated_at") or now_iso()),
        )

    def _index_decision_row(self, dec: dict[str, Any]) -> None:
        conn = self._conn()
        doc_key = f"dec:{dec['id']}"
        self._upsert_search_doc(
            conn,
            doc_key=doc_key,
            session_id=str(dec["session_id"]),
            project_cwd=str(dec.get("project_cwd") or ""),
            doc_kind="decision",
            ref_id=str(dec["id"]),
            episode_index=-1,
            turn_start=int(dec.get("source_turn_index") or 0),
            turn_end=int(dec.get("source_turn_index") or 0),
            title=f"[결정 · {dec['category']}] #{dec['id']} ({dec['status']})",
            body=str(dec["summary"] or ""),
            files=[],
            timestamp=str(dec.get("created_at") or now_iso()),
        )

    def upsert_audit_events_batch(
        self, session_id: str, events: list[dict[str, Any]]
    ) -> int:
        if not events:
            return 0
        with self._lock:
            conn = self._conn()
            max_pre = 0
            for ev in events:
                if ev["kind"] == "compaction" and int(ev.get("int_a") or 0) > max_pre:
                    max_pre = int(ev.get("int_a") or 0)
                conn.execute(
                    """
                    INSERT INTO audit_events (
                        session_id, event_uid, kind, line_no, timestamp,
                        int_a, int_b, int_c, text_a, text_b
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, event_uid) DO UPDATE SET
                        line_no = excluded.line_no,
                        int_a = excluded.int_a,
                        int_b = excluded.int_b,
                        int_c = excluded.int_c,
                        text_a = excluded.text_a,
                        text_b = excluded.text_b
                    """,
                    (
                        session_id,
                        str(ev["event_uid"]),
                        str(ev["kind"]),
                        int(ev.get("line_no") or 0),
                        str(ev.get("timestamp") or ""),
                        int(ev.get("int_a") or 0),
                        int(ev.get("int_b") or 0),
                        int(ev.get("int_c") or 0),
                        str(ev.get("text_a") or ""),
                        str(ev.get("text_b") or ""),
                    ),
                )
            if max_pre > 0:
                conn.execute(
                    """
                    UPDATE sessions
                    SET peak_context_tokens = CASE WHEN ? > peak_context_tokens THEN ? ELSE peak_context_tokens END
                    WHERE session_id = ?
                    """,
                    (max_pre, max_pre, session_id),
                )
            conn.commit()
        return len(events)

    def upsert_artifact(
        self,
        *,
        artifact_id: str,
        session_id: str,
        kind: str,
        title: str,
        content: str,
        project_cwd: str = "",
        language: str = "markdown",
        path_or_url: str = "",
        updated_at: str | None = None,
    ) -> None:
        ts = updated_at or now_iso()
        norm_cwd = normalize_cwd(project_cwd)
        with self._lock:
            conn = self._conn()
            if not norm_cwd and session_id:
                srow = conn.execute(
                    "SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if srow and srow["cwd"]:
                    norm_cwd = str(srow["cwd"])

            prev = conn.execute(
                "SELECT content, version FROM artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            changed = False
            ver = 1
            if prev is None:
                conn.execute(
                    """
                    INSERT INTO artifacts (
                        artifact_id, session_id, project_cwd, kind, title, language,
                        path_or_url, content, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        artifact_id,
                        session_id,
                        norm_cwd,
                        kind,
                        title,
                        language,
                        path_or_url,
                        content,
                        ts,
                    ),
                )
                changed = True
            elif prev["content"] != content:
                ver = int(prev["version"]) + 1
                conn.execute(
                    """
                    UPDATE artifacts SET
                        session_id = ?,
                        project_cwd = CASE WHEN ? != '' THEN ? ELSE project_cwd END,
                        title = ?,
                        language = ?,
                        path_or_url = CASE WHEN ? != '' THEN ? ELSE path_or_url END,
                        content = ?,
                        version = ?,
                        updated_at = ?
                    WHERE artifact_id = ?
                    """,
                    (
                        session_id,
                        norm_cwd,
                        norm_cwd,
                        title,
                        language,
                        path_or_url,
                        path_or_url,
                        content,
                        ver,
                        ts,
                        artifact_id,
                    ),
                )
                changed = True

            if changed:
                self._index_artifact_row(
                    {
                        "artifact_id": artifact_id,
                        "session_id": session_id,
                        "project_cwd": norm_cwd,
                        "kind": kind,
                        "title": title,
                        "path_or_url": path_or_url,
                        "content": content,
                        "updated_at": ts,
                    }
                )
            conn.commit()

    def add_decision(
        self,
        *,
        session_id: str,
        category: str,
        summary: str,
        project_cwd: str = "",
        supersedes_id: int | None = None,
        source_turn_index: int | None = None,
    ) -> int:
        ts = now_iso()
        norm_cwd = normalize_cwd(project_cwd)
        with self._lock:
            conn = self._conn()
            if not norm_cwd and session_id:
                srow = conn.execute(
                    "SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if srow and srow["cwd"]:
                    norm_cwd = str(srow["cwd"])

            cur = conn.execute(
                """
                INSERT INTO decisions (
                    session_id, project_cwd, category, summary, status, source_turn_index, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                (session_id, norm_cwd, category, summary, source_turn_index, ts),
            )
            new_id = int(cur.lastrowid)
            if supersedes_id is not None:
                conn.execute(
                    """
                    UPDATE decisions
                    SET status = 'superseded', superseded_by = ?, superseded_at = ?
                    WHERE id = ?
                    """,
                    (new_id, ts, supersedes_id),
                )
                old_row = conn.execute(
                    "SELECT * FROM decisions WHERE id = ?", (supersedes_id,)
                ).fetchone()
                if old_row:
                    self._index_decision_row(dict(old_row))

            new_row = conn.execute(
                "SELECT * FROM decisions WHERE id = ?", (new_id,)
            ).fetchone()
            if new_row:
                self._index_decision_row(dict(new_row))
            conn.commit()
            return new_id

    def get_cursor(self, file_path: str) -> tuple[int, int, int, int]:
        row = self._conn().execute(
            "SELECT byte_offset, mtime_ns, next_turn_index, line_count FROM sync_cursors WHERE file_path = ?",
            (file_path,),
        ).fetchone()
        if row is None:
            return 0, 0, 0, 0
        return (
            int(row["byte_offset"]),
            int(row["mtime_ns"]),
            int(row["next_turn_index"]),
            int(row["line_count"] or 0),
        )

    def set_cursor(
        self,
        file_path: str,
        byte_offset: int,
        mtime_ns: int,
        next_turn_index: int,
        line_count: int,
    ) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute(
                """
                INSERT INTO sync_cursors (file_path, byte_offset, mtime_ns, next_turn_index, line_count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    byte_offset = excluded.byte_offset,
                    mtime_ns = excluded.mtime_ns,
                    next_turn_index = excluded.next_turn_index,
                    line_count = excluded.line_count
                """,
                (file_path, byte_offset, mtime_ns, next_turn_index, line_count),
            )
            conn.commit()

    def list_sessions(
        self, source: str | None = None, limit: int = 120
    ) -> list[dict[str, Any]]:
        conn = self._conn()
        base_sql = """
            SELECT s.*,
                (
                    SELECT COUNT(*) FROM artifacts a
                    WHERE a.session_id = s.session_id
                       OR (s.cwd != '' AND a.project_cwd = s.cwd)
                ) AS artifact_count,
                (
                    SELECT COUNT(*) FROM audit_events e
                    WHERE e.session_id = s.session_id AND e.kind = 'compaction'
                ) AS compaction_count
            FROM sessions s
        """
        if source:
            rows = conn.execute(
                base_sql + " WHERE s.source = ? ORDER BY s.updated_at DESC LIMIT ?",
                (source, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                base_sql + " ORDER BY s.updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            out.append(d)
        return out

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
        return d

    def get_episodes(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT * FROM episodes WHERE session_id = ? ORDER BY episode_index {order}"
        params: list[Any] = [session_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn().execute(sql, params).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["tool_summary"] = json.loads(d.pop("tool_summary_json", "[]") or "[]")
            d["tool_errors"] = json.loads(d.pop("tool_errors_json", "[]") or "[]")
            d["files_touched"] = json.loads(d.pop("files_touched_json", "[]") or "[]")
            items.append(d)
        if newest_first:
            items.reverse()
        return items

    def get_turns(
        self,
        session_id: str,
        *,
        start_index: int | None = None,
        end_index: int | None = None,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["session_id = ?"]
        params: list[Any] = [session_id]
        if start_index is not None:
            clauses.append("turn_index >= ?")
            params.append(start_index)
        if end_index is not None:
            clauses.append("turn_index <= ?")
            params.append(end_index)
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT * FROM turns WHERE {' AND '.join(clauses)} ORDER BY turn_index {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn().execute(sql, params).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["tool_calls"] = json.loads(d.pop("tool_calls_json", "[]") or "[]")
            d["files_touched"] = json.loads(d.pop("files_touched_json", "[]") or "[]")
            items.append(d)
        if newest_first:
            items.reverse()
        return items

    def get_artifacts(self, session_id: str, project_cwd: str = "") -> list[dict[str, Any]]:
        norm_cwd = normalize_cwd(project_cwd)
        if norm_cwd:
            rows = self._conn().execute(
                """
                SELECT * FROM artifacts
                WHERE session_id = ? OR project_cwd = ?
                ORDER BY CASE WHEN session_id = ? THEN 0 ELSE 1 END, updated_at DESC
                """,
                (session_id, norm_cwd, session_id),
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM artifacts WHERE session_id = ? ORDER BY updated_at DESC",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_decisions(
        self,
        session_id: str,
        project_cwd: str = "",
        include_cwd_inherited: bool = True,
    ) -> list[dict[str, Any]]:
        norm_cwd = normalize_cwd(project_cwd)
        if include_cwd_inherited and norm_cwd:
            rows = self._conn().execute(
                """
                SELECT * FROM decisions
                WHERE session_id = ? OR project_cwd = ?
                ORDER BY id ASC
                """,
                (session_id, norm_cwd),
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM decisions WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["inherited"] = d["session_id"] != session_id
            out.append(d)
        return out

    def get_audit_events(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT * FROM audit_events WHERE session_id = ? ORDER BY line_no ASC, id ASC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_context_curve(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            """
            SELECT episode_index, start_turn_index, end_turn_index,
                   peak_context_tokens, tool_step_count, is_compaction, ended_at
            FROM episodes
            WHERE session_id = ?
            ORDER BY episode_index ASC
            """,
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_vault(
        self,
        query: str,
        *,
        session_id: str | None = None,
        project_cwd: str | None = None,
        doc_kind: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """4-way Reciprocal Rank Fusion (Lexical Stem AND/Prefix + Trigram + Concept + Vector Cosine)."""
        conn = self._conn()
        raw_q = (query or "").strip()
        if not raw_q:
            return {"parsed": {}, "matches": []}

        # Direct #episode or #turn range lookup
        turn_ref = re.match(
            r"^#?(?:ep|turn[_-]?)?(\d+)(?:\s*[-..]+\s*(\d+))?$", raw_q, re.IGNORECASE
        )
        if turn_ref and session_id:
            s_idx = int(turn_ref.group(1))
            e_idx = int(turn_ref.group(2)) if turn_ref.group(2) else s_idx
            is_ep = raw_q.lower().startswith(("#ep", "ep"))
            sess_map = self._session_lookup_map(conn)
            s_meta = sess_map.get(session_id, {})
            if is_ep:
                ep_rows = conn.execute(
                    """
                    SELECT * FROM episodes
                    WHERE session_id = ? AND episode_index BETWEEN ? AND ?
                    ORDER BY episode_index ASC LIMIT ?
                    """,
                    (session_id, s_idx, e_idx, limit),
                ).fetchall()
                return {
                    "parsed": {"direct_range": f"ep #{s_idx}..#{e_idx}"},
                    "matches": [
                        {
                            "doc_key": r["episode_id"],
                            "doc_kind": "episode",
                            "session_id": session_id,
                            "session_title": s_meta.get("title", session_id),
                            "session_source": s_meta.get("source", ""),
                            "project_cwd": s_meta.get("cwd", ""),
                            "episode_index": r["episode_index"],
                            "turn_index": r["start_turn_index"],
                            "turn_end": r["end_turn_index"],
                            "role": "summary" if r["is_compaction"] else "episode",
                            "title": (r["user_content"][:85] or s_meta.get("title", "")),
                            "content": f"{r['user_content']}\n\n{r['assistant_content']}".strip(),
                            "thinking": r["thinking_preview"],
                            "snippet_html": build_highlighted_snippet(
                                f"{r['user_content']} {r['assistant_content']}", []
                            ),
                            "files_touched": json.loads(r["files_touched_json"] or "[]"),
                            "timestamp": r["ended_at"],
                            "score": 1.0,
                            "match_channels": ["번호직접조회"],
                        }
                        for r in ep_rows
                    ],
                }
            turns = self.get_turns(
                session_id, start_index=s_idx, end_index=e_idx, limit=limit
            )
            return {
                "parsed": {"direct_range": f"turn #{s_idx}..#{e_idx}"},
                "matches": [
                    {
                        "doc_key": f"{session_id}:turn:{t['turn_index']}",
                        "doc_kind": "turn",
                        "session_id": session_id,
                        "session_title": s_meta.get("title", session_id),
                        "session_source": s_meta.get("source", ""),
                        "project_cwd": s_meta.get("cwd", ""),
                        "episode_index": -1,
                        "turn_index": t["turn_index"],
                        "turn_end": t["turn_index"],
                        "role": t["role"],
                        "title": f"Turn #{t['turn_index']} ({t['role']})",
                        "content": t["content"],
                        "thinking": t["thinking"],
                        "snippet_html": build_highlighted_snippet(t["content"], []),
                        "files_touched": t["files_touched"],
                        "timestamp": t["timestamp"],
                        "score": 1.0,
                        "match_channels": ["턴번호조회"],
                    }
                    for t in turns
                ],
            }

        parsed = parse_search_query(raw_q)
        norm_cwd = normalize_cwd(project_cwd or "")

        filter_clauses: list[str] = []
        filter_params: list[Any] = []
        if session_id:
            filter_clauses.append("d.session_id = ?")
            filter_params.append(session_id)
        if norm_cwd:
            filter_clauses.append("d.project_cwd = ?")
            filter_params.append(norm_cwd)
        if doc_kind:
            filter_clauses.append("d.doc_kind = ?")
            filter_params.append(doc_kind)
        where_extra = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

        rrf_k = 60.0
        rrf_scores: dict[str, float] = {}
        channels: dict[str, list[str]] = {}
        semantic_sim: dict[str, float] = {}

        def add_ranked(keys: list[str], label: str, weight: float = 1.0) -> None:
            for rank_idx, dk in enumerate(keys, start=1):
                rrf_scores[dk] = rrf_scores.get(dk, 0.0) + weight / (rrf_k + rank_idx)
                ch = channels.setdefault(dk, [])
                if label not in ch:
                    ch.append(label)

        # Channel 1A: Exact/Prefix Stem AND match (highest precision)
        if parsed["fts_and"]:
            try:
                rows = conn.execute(
                    f"""
                    SELECT d.doc_key
                    FROM search_fts_lex
                    JOIN search_docs d ON d.id = search_fts_lex.rowid
                    WHERE search_fts_lex MATCH ? {where_extra}
                    ORDER BY bm25(search_fts_lex, 5.0, 3.0, 2.0, 2.5) ASC
                    LIMIT 35
                    """,
                    [parsed["fts_and"], *filter_params],
                ).fetchall()
                add_ranked([str(r["doc_key"]) for r in rows], "어간일치", weight=1.45)
            except sqlite3.OperationalError:
                pass

        # Channel 1B: Multi-term OR fallback when AND is sparse
        if parsed["fts_or"] and len(rrf_scores) < limit:
            try:
                rows = conn.execute(
                    f"""
                    SELECT d.doc_key
                    FROM search_fts_lex
                    JOIN search_docs d ON d.id = search_fts_lex.rowid
                    WHERE search_fts_lex MATCH ? {where_extra}
                    ORDER BY bm25(search_fts_lex, 4.0, 2.5, 1.5, 2.0) ASC
                    LIMIT 25
                    """,
                    [parsed["fts_or"], *filter_params],
                ).fetchall()
                add_ranked([str(r["doc_key"]) for r in rows], "부분키워드", weight=0.75)
            except sqlite3.OperationalError:
                pass

        # Channel 2: Trigram substring match (>=3 chars) + 2-char CJK LIKE fallback
        if parsed["fts_trigram"]:
            try:
                rows = conn.execute(
                    f"""
                    SELECT d.doc_key
                    FROM search_fts_tri
                    JOIN search_docs d ON d.id = search_fts_tri.rowid
                    WHERE search_fts_tri MATCH ? {where_extra}
                    ORDER BY bm25(search_fts_tri, 4.0, 2.0, 2.5) ASC
                    LIMIT 35
                    """,
                    [parsed["fts_trigram"], *filter_params],
                ).fetchall()
                add_ranked([str(r["doc_key"]) for r in rows], "부분문자열", weight=1.15)
            except sqlite3.OperationalError:
                pass

        for cjk2 in parsed["short_cjk"]:
            pat = f"%{cjk2}%"
            rows = conn.execute(
                f"""
                SELECT d.doc_key
                FROM search_docs d
                WHERE (d.title LIKE ? OR d.body LIKE ?) {where_extra}
                ORDER BY d.timestamp DESC
                LIMIT 25
                """,
                [pat, pat, *filter_params],
            ).fetchall()
            add_ranked([str(r["doc_key"]) for r in rows], "어근포함", weight=1.1)

        # Channel 3: Cross-lingual Bilingual Concept Expansion (Korean <-> English technical terms)
        if parsed["fts_concept"]:
            try:
                rows = conn.execute(
                    f"""
                    SELECT d.doc_key
                    FROM search_fts_lex
                    JOIN search_docs d ON d.id = search_fts_lex.rowid
                    WHERE search_fts_lex MATCH ? {where_extra}
                    ORDER BY bm25(search_fts_lex, 3.5, 2.5, 1.5, 2.0) ASC
                    LIMIT 25
                    """,
                    [parsed["fts_concept"], *filter_params],
                ).fetchall()
                add_ranked([str(r["doc_key"]) for r in rows], "개념확장", weight=0.85)
            except sqlite3.OperationalError:
                pass

        # Channel 4: Dense Vector Semantic Similarity (Neural if configured, else Local 256-d Sketch)
        cfg = load_config()
        v_clauses: list[str] = []
        v_params: list[Any] = []
        if session_id:
            v_clauses.append("session_id = ?")
            v_params.append(session_id)
        if norm_cwd:
            v_clauses.append("project_cwd = ?")
            v_params.append(norm_cwd)
        if doc_kind:
            v_clauses.append("doc_kind = ?")
            v_params.append(doc_kind)

        neural_q = (
            compute_neural_vector(raw_q, cfg, timeout_sec=2.2)
            if cfg.get("embed_provider", "local") != "local"
            else None
        )
        if neural_q is not None:
            q_model, q_dim, q_blob = neural_q
        else:
            q_model = "local-subword-256"
            q_dim = LOCAL_EMBED_DIM
            q_blob = compute_local_semantic_vector(raw_q)

        v_where = (
            "WHERE model = ? AND " + " AND ".join(v_clauses)
            if v_clauses
            else "WHERE model = ?"
        )
        cand_rows = conn.execute(
            f"SELECT doc_key, vec FROM search_vectors {v_where}",
            [q_model, *v_params],
        ).fetchall()
        vec_ranked = cosine_rank_vectors(
            q_blob,
            q_dim,
            [(str(r["doc_key"]), bytes(r["vec"])) for r in cand_rows],
            min_score=0.15 if q_model == "local-subword-256" else 0.30,
            top_k=30,
        )
        if vec_ranked:
            for dk, sim in vec_ranked:
                semantic_sim[dk] = sim
            add_ranked([dk for dk, _ in vec_ranked], "의미유사도", weight=1.0)

        if not rrf_scores:
            return {"parsed": parsed, "matches": []}

        top_keys = [
            dk
            for dk, _ in sorted(
                rrf_scores.items(), key=lambda kv: kv[1], reverse=True
            )[:limit]
        ]
        placeholders = ",".join("?" for _ in top_keys)
        doc_rows = {
            str(r["doc_key"]): dict(r)
            for r in conn.execute(
                f"SELECT * FROM search_docs WHERE doc_key IN ({placeholders})",
                top_keys,
            ).fetchall()
        }
        sess_map = self._session_lookup_map(conn)

        results: list[dict[str, Any]] = []
        for dk in top_keys:
            doc = doc_rows.get(dk)
            if not doc:
                continue
            sid = str(doc["session_id"])
            s_meta = sess_map.get(sid, {})
            files = [f for f in str(doc["files_text"] or "").split(" ") if f]
            results.append(
                {
                    "doc_key": dk,
                    "doc_kind": doc["doc_kind"],
                    "ref_id": doc["ref_id"],
                    "session_id": sid,
                    "session_title": s_meta.get("title", sid),
                    "session_source": s_meta.get("source", ""),
                    "project_cwd": doc["project_cwd"] or s_meta.get("cwd", ""),
                    "episode_index": doc["episode_index"],
                    "turn_index": doc["turn_start"],
                    "turn_end": doc["turn_end"],
                    "role": doc["doc_kind"],
                    "title": doc["title"],
                    "content": doc["body"],
                    "thinking": "",
                    "snippet_html": build_highlighted_snippet(
                        doc["body"], parsed["highlight_terms"]
                    ),
                    "files_touched": files,
                    "timestamp": doc["timestamp"],
                    "score": round(rrf_scores[dk], 5),
                    "semantic_similarity": round(semantic_sim.get(dk, 0.0), 3),
                    "match_channels": channels.get(dk, []),
                }
            )
        return {"parsed": parsed, "matches": results}

    def _session_lookup_map(self, conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
        rows = conn.execute(
            "SELECT session_id, title, source, cwd FROM sessions"
        ).fetchall()
        return {
            str(r["session_id"]): {
                "title": str(r["title"] or r["session_id"]),
                "source": str(r["source"] or ""),
                "cwd": str(r["cwd"] or ""),
            }
            for r in rows
        }
