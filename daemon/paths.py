"""Path resolution, local configuration, token management, and secret redaction."""
from __future__ import annotations

import json
import os
import pathlib
import re
import secrets
import sys
from datetime import datetime, timezone
from typing import Any

BLOCKED_FILENAME_RE = re.compile(
    r"(\.credentials|\.key$|token|secret|cookie|password|auth)", re.IGNORECASE
)

_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{24,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{24,}"),
)
_KV_SECRET_RE = re.compile(
    r'("?(?:access_?token|refresh_?token|api_?key|csrf_?token|client_?secret)"?\s*[:=]\s*")[^"]+(")',
    re.IGNORECASE,
)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_SYS_REMINDER_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>", re.DOTALL
)
_ADD_META_RE = re.compile(
    r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL
)
_SETTINGS_CHG_RE = re.compile(
    r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL
)
_CODEX_ENV_RE = re.compile(
    r"<environment_context>.*?</environment_context>", re.DOTALL
)
_CODEX_INSTR_RE = re.compile(
    r"<(?:user_instructions|permissions instructions|developer_instructions)>.*?</(?:user_instructions|permissions instructions|developer_instructions)>",
    re.DOTALL,
)
_CODEX_CWD_RE = re.compile(r"<cwd>\s*(.*?)\s*</cwd>", re.DOTALL)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_root() -> pathlib.Path:
    if is_frozen():
        return pathlib.Path(sys.executable).resolve().parent
    return pathlib.Path(__file__).resolve().parent.parent


def bundle_root() -> pathlib.Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen() and meipass:
        return pathlib.Path(meipass)
    return app_root()


def data_dir() -> pathlib.Path:
    d = app_root() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_db_path() -> pathlib.Path:
    return data_dir() / "continuity.db"


def config_path() -> pathlib.Path:
    return data_dir() / "config.json"


def auth_token_path() -> pathlib.Path:
    return data_dir() / "local_auth.token"


def static_dir() -> pathlib.Path:
    live_static = app_root() / "daemon" / "static"
    if live_static.is_dir():
        return live_static
    return bundle_root() / "daemon" / "static"


def extension_dir() -> pathlib.Path:
    return app_root() / "extension"


def startup_cmd_path() -> pathlib.Path:
    appdata = os.environ.get("APPDATA") or str(
        pathlib.Path.home() / "AppData" / "Roaming"
    )
    return (
        pathlib.Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / "AI-Continuity-Bridge.cmd"
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def mtime_to_iso(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def normalize_cwd(cwd: str) -> str:
    raw = (cwd or "").strip()
    if not raw:
        return ""
    norm = raw.replace("/", "\\").rstrip("\\")
    if len(norm) == 2 and norm[1] == ":":
        return norm.upper() + "\\"
    if len(norm) > 2 and norm[1] == ":":
        norm = norm[0].upper() + norm[1:]
    return norm


def ensure_local_auth_token(port: int = 8765) -> str:
    tfile = auth_token_path()
    token = ""
    if tfile.is_file():
        try:
            token = tfile.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
    if len(token) < 24:
        token = secrets.token_urlsafe(32)
        tfile.write_text(token, encoding="utf-8")

    ext_dir = extension_dir()
    if ext_dir.is_dir():
        ext_cfg = ext_dir / "local_bridge_config.json"
        payload = {
            "daemonUrl": f"http://[::1]:{port}",
            "token": token,
        }
        try:
            cur = (
                json.loads(ext_cfg.read_text(encoding="utf-8"))
                if ext_cfg.is_file()
                else {}
            )
        except Exception:
            cur = {}
        if cur != payload:
            try:
                ext_cfg.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass
    return token


DEFAULT_CONFIG: dict[str, Any] = {
    "look": "dark",
    "hue": 218,
    "embed_provider": "local",
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "bge-m3",
    "gemini_api_key": "",
    "gemini_embed_model": "gemini-embedding-001",
    "require_local_token": True,
}


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cpath = config_path()
    if cpath.is_file():
        try:
            loaded = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    for k in DEFAULT_CONFIG:
        if k in patch and patch[k] is not None:
            cfg[k] = patch[k]
    config_path().write_text(
        json.dumps(cfg, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return cfg


def public_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = dict(cfg or load_config())
    has_key = bool(str(c.get("gemini_api_key") or "").strip())
    c.pop("gemini_api_key", None)
    c["has_gemini_api_key"] = has_key
    return c


def scrub_secrets(text: str) -> str:
    if not text:
        return ""
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED_SECRET]", out)
    return _KV_SECRET_RE.sub(r"\1[REDACTED]\2", out)


def extract_codex_cwd(text: str) -> str:
    if not text:
        return ""
    m = _CODEX_CWD_RE.search(text)
    return normalize_cwd(m.group(1)) if m else ""


def strip_xml_wrappers(text: str) -> str:
    if not text:
        return ""
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    out = _SYS_REMINDER_RE.sub("", text)
    out = _ADD_META_RE.sub("", out)
    out = _SETTINGS_CHG_RE.sub("", out)
    out = _CODEX_ENV_RE.sub("", out)
    out = _CODEX_INSTR_RE.sub("", out)
    return out.strip()
