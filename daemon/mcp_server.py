"""MCP JSON-RPC 2.0 stdio server with Tools, Resources, Prompts, and live daemon proxying."""
from __future__ import annotations

import io
import json
import pathlib
import sys
import urllib.parse
import urllib.request
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from daemon import APP_VERSION
from daemon.db import DEFAULT_DB_PATH
from daemon.paths import ensure_local_auth_token
from daemon.service import ContinuityService

TOOLS_SCHEMA = [
    {
        "name": "continuity_list_sessions",
        "description": "List recent sessions across Local Claude, Antigravity, Codex, and Web (Claude/Gemini/ChatGPT) with episode and compaction counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "continuity_get_handoff",
        "description": "Generate an episode-grouped, Git-anchored handoff packet for cross-account or cross-model task continuation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "recent_episodes": {"type": "integer", "default": 6},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "continuity_search_vault",
        "description": "Hybrid 4-way RRF semantic search across episodes, thinking blocks, artifacts, and decisions (Korean stems, trigrams, bilingual concepts, and vector similarity).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "session_id": {"type": "string"},
                "cwd": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["episode", "artifact", "decision"],
                },
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "continuity_save_checkpoint",
        "description": "Record an active constraint, design decision, or next action (optionally superseding an older decision ID). Inherited across sessions sharing the same working directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "category": {
                    "type": "string",
                    "enum": ["constraint", "decision", "next_action", "checkpoint"],
                    "default": "decision",
                },
                "summary": {"type": "string"},
                "project_cwd": {"type": "string"},
                "supersedes_id": {"type": "integer"},
            },
            "required": ["session_id", "summary"],
        },
    },
    {
        "name": "continuity_audit_session",
        "description": "Inspect session compaction drops, context growth curve, large tool outputs, and episode execution stats.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
        },
    },
]

PROMPTS_SCHEMA = [
    {
        "name": "handoff-latest",
        "description": "가장 최근 작업 세션의 이어받기 패킷을 현재 대화에 불러옵니다.",
        "arguments": [
            {
                "name": "source",
                "description": "특정 소스 필터 (선택: claude-local, antigravity, claude-web, gemini-web)",
                "required": False,
            }
        ],
    },
    {
        "name": "recall-topic",
        "description": "특정 주제나 코드 심볼에 대한 과거 대화·문서·결정 기록을 하이브리드 검색으로 회상합니다.",
        "arguments": [
            {
                "name": "query",
                "description": "검색할 주제, 파일명, 함수명 또는 키워드",
                "required": True,
            }
        ],
    },
]


class ContinuityMCPServer:
    """Delegates to the running local daemon over authenticated HTTP, with in-process fallback."""

    def __init__(
        self,
        db_path: pathlib.Path = DEFAULT_DB_PATH,
        daemon_port: int = 8765,
    ) -> None:
        self.db_path = db_path
        self.daemon_port = daemon_port
        self._fallback_svc: ContinuityService | None = None
        self._cached_base: str | None = None

    def _resolve_daemon_base(self) -> str | None:
        import socket

        if self._cached_base:
            return self._cached_base
        for family, host, url in (
            (socket.AF_INET6, "::1", f"http://[::1]:{self.daemon_port}"),
            (socket.AF_INET, "127.0.0.1", f"http://127.0.0.1:{self.daemon_port}"),
        ):
            try:
                with socket.socket(family, socket.SOCK_STREAM) as s:
                    s.settimeout(0.15)
                    if s.connect_ex((host, self.daemon_port)) == 0:
                        self._cached_base = url
                        return url
            except OSError:
                continue
        return None

    def _daemon_request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        base = self._resolve_daemon_base()
        if not base:
            return None
        token = ensure_local_auth_token(port=self.daemon_port)
        try:
            data = (
                json.dumps(body, ensure_ascii=False).encode("utf-8")
                if body is not None
                else None
            )
            req = urllib.request.Request(
                f"{base}{path}",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "X-Continuity-Token": token,
                },
                method=method,
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("ok"):
                    return parsed
        except Exception:
            self._cached_base = None
        return None

    def _local_svc(self) -> ContinuityService:
        if self._fallback_svc is None:
            self._fallback_svc = ContinuityService(self.db_path)
        self._fallback_svc.sync()
        return self._fallback_svc

    def _list_sessions(self, source: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        qs = urllib.parse.urlencode(
            {k: v for k, v in {"source": source, "limit": str(limit)}.items() if v}
        )
        remote = self._daemon_request(f"/api/sessions?{qs}")
        if remote is not None:
            return remote.get("sessions") or []
        return self._local_svc().list_sessions(source, limit)

    def _get_handoff(self, session_id: str, recent_episodes: int = 6) -> dict[str, Any]:
        enc = urllib.parse.quote(session_id, safe="")
        remote = self._daemon_request(
            f"/api/handoff/{enc}?recent_episodes={recent_episodes}&target=mcp-client"
        )
        if remote is not None:
            return remote
        return self._local_svc().build_handoff(
            session_id,
            recent_episodes=recent_episodes,
            target_platform="mcp-client",
        )

    def _search(
        self,
        query: str,
        session_id: str | None = None,
        cwd: str | None = None,
        kind: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        params = {"q": query, "limit": str(limit)}
        if session_id:
            params["session_id"] = session_id
        if cwd:
            params["cwd"] = cwd
        if kind:
            params["kind"] = kind
        remote = self._daemon_request(f"/api/search?{urllib.parse.urlencode(params)}")
        if remote is not None:
            return remote
        return self._local_svc().search_vault(query, session_id, cwd, kind, limit)

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        if req_id is None:
            return None
        method = msg.get("method")
        params = msg.get("params") or {}
        try:
            if method == "initialize":
                client_ver = str(params.get("protocolVersion") or "2025-06-18")
                proto = client_ver if client_ver in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-06-18"
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {
                            "tools": {},
                            "resources": {},
                            "prompts": {},
                        },
                        "serverInfo": {
                            "name": "ai-continuity-bridge",
                            "version": APP_VERSION,
                        },
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}
            if method == "tools/call":
                text = self._dispatch_tool(
                    str(params.get("name")), params.get("arguments") or {}
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": False,
                    },
                }
            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"resources": self._list_resources()},
                }
            if method == "resources/read":
                uri = str(params.get("uri") or "")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"contents": [self._read_resource(uri)]},
                }
            if method == "prompts/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"prompts": PROMPTS_SCHEMA},
                }
            if method == "prompts/get":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": self._get_prompt(
                        str(params.get("name") or ""),
                        params.get("arguments") or {},
                    ),
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    def _list_resources(self) -> list[dict[str, Any]]:
        sessions = self._list_sessions(limit=12)
        items: list[dict[str, Any]] = [
            {
                "uri": "continuity://latest/handoff",
                "name": "최신 세션 이어받기 패킷",
                "description": "가장 최근 활동 세션의 구조화된 이어받기 마크다운",
                "mimeType": "text/markdown",
            }
        ]
        for s in sessions:
            sid = s["session_id"]
            items.append(
                {
                    "uri": f"continuity://session/{urllib.parse.quote(sid, safe='')}/handoff",
                    "name": f"[{s['source']}] {s['title'][:60]}",
                    "description": f"대화 {s.get('episode_count', 0)}회 · cwd: {s.get('cwd') or 'N/A'}",
                    "mimeType": "text/markdown",
                }
            )
        return items

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "continuity://latest/handoff":
            sessions = self._list_sessions(limit=1)
            if not sessions:
                return {"uri": uri, "mimeType": "text/markdown", "text": "(저장된 세션 없음)"}
            pkg = self._get_handoff(sessions[0]["session_id"])
            return {"uri": uri, "mimeType": "text/markdown", "text": pkg["prompt_capsule"]}

        prefix = "continuity://session/"
        suffix = "/handoff"
        if uri.startswith(prefix) and uri.endswith(suffix):
            raw_sid = urllib.parse.unquote(uri[len(prefix) : -len(suffix)])
            pkg = self._get_handoff(raw_sid)
            return {"uri": uri, "mimeType": "text/markdown", "text": pkg["prompt_capsule"]}

        raise ValueError(f"Unknown resource URI: {uri}")

    def _get_prompt(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "handoff-latest":
            sessions = self._list_sessions(source=args.get("source"), limit=1)
            if not sessions:
                text = "저장된 이전 세션이 없습니다."
            else:
                text = self._get_handoff(sessions[0]["session_id"])["prompt_capsule"]
            return {
                "description": "최신 세션 이어받기 패킷",
                "messages": [
                    {"role": "user", "content": {"type": "text", "text": text}}
                ],
            }
        if name == "recall-topic":
            q = str(args.get("query") or "").strip()
            res = self._search(q, limit=8)
            return {
                "description": f"'{q}' 검색 회상 결과",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": res["evidence_reply_markdown"],
                        },
                    }
                ],
            }
        raise ValueError(f"Unknown prompt: {name}")

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == "continuity_list_sessions":
            rows = self._list_sessions(args.get("source"), int(args.get("limit", 25)))
            return "\n".join(
                [
                    "# 세션 목록",
                    "",
                    *[
                        f"- `{s['session_id']}` | `{s['source']}` (`{s['status']}`) | **{s['title']}** | 대화: `{s.get('episode_count', 0)}`회 (스텝 `{s['turn_count']}`) | 압축: `{s.get('compaction_count', 0)}`"
                        for s in rows
                    ],
                ]
            )
        if name == "continuity_get_handoff":
            re_cnt = int(args.get("recent_episodes", args.get("recent_turns", 6)))
            pkg = self._get_handoff(str(args["session_id"]), recent_episodes=re_cnt)
            return pkg["prompt_capsule"]
        if name == "continuity_search_vault":
            res = self._search(
                str(args["query"]),
                args.get("session_id"),
                args.get("cwd"),
                args.get("kind"),
                int(args.get("limit", 10)),
            )
            return res["evidence_reply_markdown"]
        if name in ("continuity_save_checkpoint", "continuity_save_decision"):
            payload = {
                "session_id": str(args["session_id"]),
                "category": str(args.get("category", "decision")),
                "summary": str(args["summary"]),
                "project_cwd": str(args.get("project_cwd") or ""),
                "supersedes_id": args.get("supersedes_id"),
            }
            remote = self._daemon_request("/api/decisions", method="POST", body=payload)
            if remote is not None:
                did = remote["decision_id"]
            else:
                sup = (
                    int(args["supersedes_id"])
                    if args.get("supersedes_id") is not None
                    else None
                )
                did = self._local_svc().add_decision(
                    session_id=str(args["session_id"]),
                    category=str(args.get("category", "decision")),
                    summary=str(args["summary"]),
                    project_cwd=str(args.get("project_cwd") or ""),
                    supersedes_id=sup,
                )
            return f"결정 기록 #{did} 저장됨 (`{args['session_id']}`)."
        if name == "continuity_audit_session":
            sid = str(args["session_id"])
            enc = urllib.parse.quote(sid, safe="")
            rep = self._daemon_request(f"/api/audit/{enc}")
            if rep is None:
                rep = self._local_svc().audit_session(sid)
            m = rep["metrics"]
            lines = [
                f"# 세션 진단 — {rep['session']['title']} (`{rep['session']['session_id']}`)",
                f"- 에피소드: {m.get('episode_count', 0)}회, 도구 스텝: {m.get('tool_step_count', 0)}회",
                f"- 컨텍스트 압축: {m['compaction_count']}회 (25분 내 연속: {m['rapid_compaction_count']}회), 누적 축소 토큰: {m['cumulative_dropped_tokens']:,}",
                f"- 최대 컨텍스트: {m['peak_context_tokens']:,}, 대용량 출력: {m.get('large_output_count', 0)}건, 일괄 덤프: {m['bulk_cat_command_count']}건",
                f"- 웹 검색: {m['web_search_count']}회 / 파일 편집: {m['file_write_count']}회",
                "",
                *[
                    f"- [{f['severity'].upper()}] **{f['title']}**: {f['detail']}"
                    for f in rep["findings"]
                ],
            ]
            if rep.get("corrective_prompt"):
                lines.extend(["", rep["corrective_prompt"]])
            return "\n".join(lines)
        raise ValueError(f"Unknown tool: {name}")


def main() -> None:
    if sys.stdin is None or sys.stdout is None:
        return
    in_s = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    out_s = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    server = ContinuityMCPServer()
    for raw in in_s:
        line = raw.strip()
        if not line:
            continue
        try:
            resp = server.handle_request(json.loads(line))
        except json.JSONDecodeError:
            continue
        if resp is not None:
            out_s.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_s.flush()


if __name__ == "__main__":
    main()
