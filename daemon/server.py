"""HTTP REST, SSE push stream, and static UI server with local token + HttpOnly cookie auth."""
from __future__ import annotations

import argparse
import hmac
from http.cookies import SimpleCookie
import json
import mimetypes
import pathlib
import queue
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from daemon import APP_VERSION
from daemon.db import DEFAULT_DB_PATH
from daemon.paths import ensure_local_auth_token, load_config, static_dir
from daemon.service import ContinuityService, format_evidence_reply

mimetypes.add_type("font/woff2", ".woff2")


def _bool_qs(qs: dict[str, list[str]], key: str, default: bool = True) -> bool:
    vals = qs.get(key)
    if not vals:
        return default
    return vals[0].strip().lower() not in ("0", "false", "no", "off")


def make_handler(svc: ContinuityService, auth_token: str) -> type[BaseHTTPRequestHandler]:
    sdir = static_dir().resolve()

    class Handler(BaseHTTPRequestHandler):
        server_version = f"AIContinuityBridge/{APP_VERSION}"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_security_headers(
            self,
            *,
            cache_static: bool = False,
            set_session_cookie: bool = False,
            allow_ext_cors: bool = False,
        ) -> None:
            self.send_header(
                "Cache-Control",
                "public, max-age=86400" if cache_static else "no-store",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            if set_session_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"acb_token={auth_token}; HttpOnly; SameSite=Strict; Path=/",
                )
            if allow_ext_cors:
                origin = (self.headers.get("Origin") or "").strip()
                if origin.startswith(("chrome-extension://", "moz-extension://", "extension://")):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header(
                        "Access-Control-Allow-Headers",
                        "Content-Type, X-Continuity-Token, X-Continuity-Client, Authorization",
                    )
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _reject_foreign(self) -> bool:
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
            host = (self.headers.get("Host") or "").strip().lower()
            origin = (self.headers.get("Origin") or "").strip().lower()
            site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            from_ext = origin.startswith(
                ("chrome-extension://", "moz-extension://", "extension://")
            )
            same_origin = origin in {f"http://{h}" for h in hosts}
            origin_ok = not origin or same_origin or from_ext
            nav = (
                self.command == "GET"
                and (self.headers.get("Sec-Fetch-Mode") or "").strip().lower() == "navigate"
            )
            site_ok = site in ("", "same-origin", "none") or from_ext or nav
            if host in hosts and origin_ok and site_ok:
                return False
            self._send_json(403, {"ok": False, "error": "forbidden_origin"})
            return True

        def _extract_client_token(self) -> str:
            hdr = (self.headers.get("X-Continuity-Token") or "").strip()
            if hdr:
                return hdr
            bearer = (self.headers.get("Authorization") or "").strip()
            if bearer.lower().startswith("bearer "):
                return bearer[7:].strip()
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                jar = SimpleCookie()
                try:
                    jar.load(raw_cookie)
                    if "acb_token" in jar:
                        return jar["acb_token"].value
                except Exception:
                    pass
            return ""

        def _require_auth(self) -> bool:
            cfg = load_config()
            if not cfg.get("require_local_token", True):
                return True
            candidate = self._extract_client_token()
            if candidate and hmac.compare_digest(candidate, auth_token):
                return True
            self._send_json(
                401,
                {
                    "ok": False,
                    "error": "unauthorized_local_client",
                    "hint": "로컬 인증 토큰이 필요합니다. 데스크톱 앱 설정에서 확장 폴더를 다시 로드하거나 토큰을 확인하세요.",
                },
            )
            return False

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_security_headers(allow_ext_cors=True)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 25 * 1024 * 1024))
            return json.loads(raw.decode("utf-8", errors="replace"))

        def do_OPTIONS(self) -> None:
            if self._reject_foreign():
                return
            self.send_response(204)
            self._send_security_headers(allow_ext_cors=True)
            self.end_headers()

        def do_GET(self) -> None:
            if self._reject_foreign():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path == "/api/ping":
                    self._send_json(200, {"ok": True, "version": APP_VERSION})
                    return

                if not path.startswith("/api/"):
                    self._serve_static(path)
                    return

                if not self._require_auth():
                    return

                if path == "/api/events":
                    self._stream_sse()
                elif path == "/api/health":
                    self._send_json(200, {"ok": True, **svc.health_summary()})
                elif path == "/api/settings":
                    self._send_json(200, {"ok": True, "settings": svc.get_settings()})
                elif path == "/api/sessions":
                    src = qs.get("source", [None])[0] or None
                    lim = int(qs.get("limit", ["120"])[0])
                    self._send_json(200, {"ok": True, "sessions": svc.list_sessions(src, lim)})
                elif path.startswith("/api/sessions/") and path.endswith("/spans"):
                    mid = path[len("/api/sessions/") : -len("/spans")].rstrip("/")
                    sid = urllib.parse.unquote(mid)
                    s_turn = int(qs.get("start", ["0"])[0])
                    e_turn = int(qs.get("end", [str(s_turn)])[0])
                    spans = svc.get_episode_spans(sid, s_turn, e_turn)
                    self._send_json(200, {"ok": True, "spans": spans})
                elif path.startswith("/api/sessions/"):
                    sid = urllib.parse.unquote(path[len("/api/sessions/") :])
                    lim = int(qs.get("episode_limit", qs.get("turn_limit", ["80"]))[0])
                    self._send_json(200, {"ok": True, **svc.get_session_detail(sid, lim)})
                elif path.startswith("/api/handoff/"):
                    sid = urllib.parse.unquote(path[len("/api/handoff/") :])
                    re_cnt = int(qs.get("recent_episodes", qs.get("recent_turns", ["6"]))[0])
                    tgt = qs.get("target", ["universal"])[0]
                    pkg = svc.build_handoff(
                        sid,
                        recent_episodes=re_cnt,
                        target_platform=tgt,
                        include_goal=_bool_qs(qs, "goal", True),
                        include_decisions=_bool_qs(qs, "decisions", True),
                        include_git_state=_bool_qs(qs, "git", True),
                        include_artifacts=_bool_qs(qs, "artifacts", True),
                        include_history_summary=_bool_qs(qs, "history", True),
                    )
                    self._send_json(200, {"ok": True, **pkg})
                elif path.startswith("/api/audit/"):
                    sid = urllib.parse.unquote(path[len("/api/audit/") :])
                    self._send_json(200, {"ok": True, **svc.audit_session(sid)})
                elif path == "/api/search":
                    q = qs.get("q", [""])[0]
                    sid = qs.get("session_id", [None])[0] or None
                    cwd = qs.get("cwd", [None])[0] or None
                    kind = qs.get("kind", [None])[0] or None
                    lim = int(qs.get("limit", ["18"])[0])
                    self._send_json(
                        200,
                        {"ok": True, **svc.search_vault(q, sid, cwd, kind, lim)},
                    )
                else:
                    self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            if self._reject_foreign():
                return
            if not self._require_auth():
                return
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/sync":
                    stats = svc.sync()
                    self._send_json(
                        200,
                        {"ok": True, "synced_at": svc.last_sync_at, "stats": stats},
                    )
                elif path == "/api/reindex":
                    threading.Thread(
                        target=svc.db.rebuild_all_derived,
                        daemon=True,
                        name="continuity-manual-reindex",
                    ).start()
                    self._send_json(200, {"ok": True, "reindexing": True})
                elif path == "/api/settings":
                    updated = svc.update_settings(self._read_json())
                    self._send_json(200, {"ok": True, "settings": updated})
                elif path == "/api/ingest/browser":
                    res = svc.ingest_browser(self._read_json())
                    self._send_json(200, {"ok": True, **res})
                elif path == "/api/decisions":
                    b = self._read_json()
                    sup = (
                        int(b["supersedes_id"])
                        if b.get("supersedes_id") not in (None, "")
                        else None
                    )
                    did = svc.add_decision(
                        session_id=str(b.get("session_id") or "").strip(),
                        category=str(b.get("category") or "decision").strip(),
                        summary=str(b.get("summary") or ""),
                        project_cwd=str(b.get("project_cwd") or ""),
                        supersedes_id=sup,
                    )
                    self._send_json(200, {"ok": True, "decision_id": did})
                else:
                    self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def _stream_sse(self) -> None:
            self.send_response(200)
            self._send_security_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            sub_q = svc.subscribe_events()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = sub_q.get(timeout=18.0)
                        if ev.get("type") == "shutdown":
                            break
                        msg = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                svc.unsubscribe_events(sub_q)

        def _serve_static(self, req_path: str) -> None:
            is_root_html = req_path in ("/", "", "/index.html")
            rel = "index.html" if is_root_html else req_path.lstrip("/")
            if rel.startswith("static/"):
                rel = rel[len("static/") :]
            target = (sdir / rel).resolve()
            if not str(target).startswith(str(sdir)) or not target.is_file():
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            is_font = target.suffix.lower() in (".woff2", ".woff", ".ttf")
            data = target.read_bytes()
            self.send_response(200)
            self._send_security_headers(
                cache_static=is_font,
                set_session_cookie=is_root_html,
            )
            ctype = mime or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


class _ThreadingHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True


class _ThreadingHTTPServerV4(ThreadingHTTPServer):
    daemon_threads = True


def _bind(
    host: str, port: int, handler: type[BaseHTTPRequestHandler]
) -> tuple[ThreadingHTTPServer, str]:
    if ":" in host:
        try:
            return _ThreadingHTTPServerV6((host, port), handler), host
        except OSError:
            host = "127.0.0.1"
    return _ThreadingHTTPServerV4((host, port), handler), host


def is_port_in_use(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def start_embedded_server(
    host: str = "::1",
    port: int = 8765,
    db_path: pathlib.Path = DEFAULT_DB_PATH,
) -> tuple[ContinuityService, ThreadingHTTPServer, str]:
    token = ensure_local_auth_token(port=port)
    svc = ContinuityService(db_path=db_path)
    httpd, bound_host = _bind(host, port, make_handler(svc, token))
    shown = f"[{bound_host}]" if ":" in bound_host else bound_host
    url = f"http://{shown}:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True, name="continuity-httpd").start()
    svc.start_background_sync(interval_sec=4.0)
    return svc, httpd, url


def run_server(
    host: str = "::1",
    port: int = 8765,
    db_path: pathlib.Path = DEFAULT_DB_PATH,
) -> None:
    token = ensure_local_auth_token(port=port)
    svc = ContinuityService(db_path=db_path)
    httpd, bound_host = _bind(host, port, make_handler(svc, token))
    shown = f"[{bound_host}]" if ":" in bound_host else bound_host
    print(f"[AI Continuity Bridge] Listening on http://{shown}:{port}", flush=True)
    svc.start_background_sync(interval_sec=4.0)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()
        httpd.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Continuity Bridge Daemon")
    parser.add_argument("--host", default="::1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH))
    parser.add_argument("--log-file", default="")
    args = parser.parse_args()

    if args.log_file or sys.stdout is None or sys.stderr is None:
        log_path = (
            pathlib.Path(args.log_file)
            if args.log_file
            else pathlib.Path(args.db).resolve().parent / "daemon.log"
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = fh
        sys.stderr = fh

    if is_port_in_use(args.host, args.port):
        return
    run_server(host=args.host, port=args.port, db_path=pathlib.Path(args.db))


__all__ = [
    "ContinuityService",
    "format_evidence_reply",
    "is_port_in_use",
    "make_handler",
    "run_server",
    "start_embedded_server",
]

if __name__ == "__main__":
    main()
