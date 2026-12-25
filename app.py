"""AI Continuity Bridge — Native Windows Desktop App (pywebview + Embedded Daemon + MCP)."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
import pathlib
import subprocess
import sys
import threading
import webbrowser
from typing import Any

from daemon.db import DEFAULT_DB_PATH
from daemon.mcp_server import main as run_mcp_main
from daemon.paths import (
    app_root,
    auth_token_path,
    data_dir,
    ensure_local_auth_token,
    extension_dir,
    is_frozen,
    load_config,
    startup_cmd_path,
)
from daemon.server import (
    is_port_in_use,
    run_server,
    start_embedded_server,
)

APP_TITLE = "AI Continuity Bridge"
DEFAULT_WIDTH = 1480
DEFAULT_HEIGHT = 920
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
DWMWA_USE_IMMERSIVE_DARK_MODE = 20


def apply_windows_titlebar_theme(title: str, is_dark: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if hwnd:
            val = ctypes.c_int(1 if is_dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
    except Exception:
        pass


def _centered_geometry(
    width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT
) -> tuple[int, int, int | None, int | None]:
    if sys.platform != "win32":
        return width, height, None, None
    try:
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            aw = rect.right - rect.left
            ah = rect.bottom - rect.top
            if aw > 400 and ah > 300:
                w = min(width, aw - 40)
                h = min(height, ah - 40)
                x = rect.left + (aw - w) // 2
                y = rect.top + (ah - h) // 2
                return w, h, x, y
    except Exception:
        pass
    return width, height, None, None


def _build_daemon_command(port: int = 8765) -> list[str]:
    exe_file = app_root() / "AIContinuityBridge.exe"
    if is_frozen():
        return [str(pathlib.Path(sys.executable).resolve()), "--daemon", "--port", str(port)]
    if exe_file.is_file():
        return [str(exe_file), "--daemon", "--port", str(port)]
    pyw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    interp = str(pyw if pyw.is_file() else pathlib.Path(sys.executable))
    return [interp, str(app_root() / "app.py"), "--daemon", "--port", str(port)]


def spawn_background_daemon(port: int = 8765) -> int:
    cmd = _build_daemon_command(port=port)
    flags = (CREATE_NO_WINDOW | DETACHED_PROCESS) if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(app_root()),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    return int(proc.pid)


class DesktopJsApi:
    """Native OS integration exposed to window.pywebview.api."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    def get_desktop_state(self) -> dict[str, Any]:
        tfile = auth_token_path()
        tok = tfile.read_text(encoding="utf-8").strip() if tfile.is_file() else ""
        return {
            "is_desktop": True,
            "keep_daemon_on_close": bool(self._state.get("keep_daemon_on_close", True)),
            "autostart_enabled": startup_cmd_path().is_file(),
            "daemon_url": str(self._state.get("daemon_url", "http://[::1]:8765")),
            "embedded_daemon": bool(self._state.get("embedded_daemon", False)),
            "app_root": str(app_root()),
            "extension_dir": str(extension_dir()),
            "data_dir": str(data_dir()),
            "local_token_preview": (tok[:6] + "…" + tok[-4:]) if len(tok) > 12 else "",
        }

    def copy_local_token(self) -> dict[str, Any]:
        tok = ensure_local_auth_token(port=int(self._state.get("port", 8765)))
        return {"ok": True, "token": tok}

    def set_window_theme(self, is_dark: bool) -> dict[str, Any]:
        apply_windows_titlebar_theme(APP_TITLE, bool(is_dark))
        return {"ok": True, "is_dark": bool(is_dark)}

    def set_keep_daemon_on_close(self, keep: bool) -> dict[str, Any]:
        self._state["keep_daemon_on_close"] = bool(keep)
        return {"ok": True, "keep_daemon_on_close": bool(keep)}

    def save_markdown_file(self, default_filename: str, content: str) -> dict[str, Any]:
        import webview

        win = self._state.get("window")
        if win is None:
            return {"ok": False, "error": "Window not ready"}
        dialog_type = getattr(getattr(webview, "FileDialog", None), "SAVE", None)
        if dialog_type is None:
            dialog_type = getattr(webview, "SAVE_DIALOG", 20)
        result = win.create_file_dialog(
            dialog_type,
            save_filename=default_filename,
            file_types=("Markdown Files (*.md)", "All Files (*.*)"),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        chosen = result[0] if isinstance(result, (list, tuple)) else str(result)
        if not chosen:
            return {"ok": False, "cancelled": True}
        out_path = pathlib.Path(chosen)
        out_path.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(out_path), "bytes": out_path.stat().st_size}

    def open_in_explorer(self, kind: str, custom_path: str = "") -> dict[str, Any]:
        if kind == "extension":
            target = extension_dir()
        elif kind == "data":
            target = data_dir()
        elif kind == "root":
            target = app_root()
        elif kind == "custom" and custom_path:
            target = pathlib.Path(custom_path)
        else:
            target = app_root()

        if not target.exists():
            return {"ok": False, "error": f"경로가 존재하지 않습니다: {target}"}
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return {"ok": True, "opened": str(target)}

    def open_external_url(self, url: str) -> dict[str, Any]:
        webbrowser.open(url)
        return {"ok": True, "url": url}

    def set_windows_autostart(self, enable: bool) -> dict[str, Any]:
        cmd_file = startup_cmd_path()
        port = int(self._state.get("port", 8765))
        if enable:
            cmd_file.parent.mkdir(parents=True, exist_ok=True)
            dcmd = _build_daemon_command(port=port)
            quoted = " ".join(f'"{part}"' for part in dcmd)
            lines = [
                "@echo off",
                f'cd /d "{app_root()}"',
                f'start "" {quoted}',
                "",
            ]
            cmd_file.write_bytes("\r\n".join(lines).encode("utf-8"))
        else:
            if cmd_file.is_file():
                cmd_file.unlink()
        return {"ok": True, "autostart_enabled": cmd_file.is_file(), "path": str(cmd_file)}

    def quit_app_and_stop_daemon(self) -> dict[str, Any]:
        self._state["keep_daemon_on_close"] = False
        self._state["stop_external_daemons"] = True
        win = self._state.get("window")
        if win is not None:
            threading.Timer(0.15, win.destroy).start()
        return {"ok": True}


def _stop_external_daemon_processes() -> None:
    if sys.platform != "win32":
        return
    my_pid = os.getpid()
    ps_cmd = (
        f"Get-CimInstance Win32_Process | "
        f"Where-Object {{ $_.ProcessId -ne {my_pid} -and ($_.CommandLine -match 'daemon\\.server' -or ($_.Name -match 'AIContinuityBridge' -and $_.CommandLine -match '--daemon')) }} | "
        f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )


def launch_desktop_gui(host: str = "::1", port: int = 8765) -> int:
    import webview

    ensure_local_auth_token(port=port)
    cfg = load_config()
    is_dark = str(cfg.get("look") or "dark") != "light"
    bg_hex = "#0d0e12" if is_dark else "#f5f4f0"

    already_v6 = is_port_in_use("::1", port)
    already_v4 = False if already_v6 else is_port_in_use("127.0.0.1", port)

    embedded_app = None
    embedded_httpd = None
    if already_v6:
        daemon_url = f"http://[::1]:{port}"
    elif already_v4:
        daemon_url = f"http://127.0.0.1:{port}"
    else:
        embedded_app, embedded_httpd, daemon_url = start_embedded_server(
            host=host, port=port, db_path=DEFAULT_DB_PATH
        )

    state: dict[str, Any] = {
        "keep_daemon_on_close": True,
        "stop_external_daemons": False,
        "daemon_url": daemon_url,
        "embedded_daemon": embedded_app is not None,
        "port": port,
        "window": None,
    }
    js_api = DesktopJsApi(state)
    w, h, x, y = _centered_geometry()
    win_kwargs: dict[str, Any] = {
        "width": w,
        "height": h,
        "min_size": (1040, 660),
        "background_color": bg_hex,
        "js_api": js_api,
        "text_select": True,
    }
    if x is not None and y is not None:
        win_kwargs["x"] = x
        win_kwargs["y"] = y

    window = webview.create_window(APP_TITLE, daemon_url, **win_kwargs)
    state["window"] = window
    window.events.shown += lambda: threading.Timer(
        0.05, lambda: apply_windows_titlebar_theme(APP_TITLE, is_dark)
    ).start()

    try:
        webview.start(gui="edgechromium")
    finally:
        if embedded_app is not None and embedded_httpd is not None:
            embedded_app.stop()
            embedded_httpd.shutdown()
            embedded_httpd.server_close()
            if state.get("keep_daemon_on_close") and not state.get("stop_external_daemons"):
                try:
                    spawn_background_daemon(port=port)
                except Exception:
                    pass
        if state.get("stop_external_daemons"):
            _stop_external_daemon_processes()

    return 0


def run_daemon_mode(host: str, port: int, log_file: str = "") -> int:
    log_path = (
        pathlib.Path(log_file)
        if log_file
        else data_dir() / "daemon.log"
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = log_fh
    sys.stderr = log_fh

    if is_port_in_use("::1", port) or is_port_in_use("127.0.0.1", port):
        print(f"[AI Continuity Bridge] Daemon already active on port {port}.", flush=True)
        return 0
    run_server(host=host, port=port, db_path=DEFAULT_DB_PATH)
    return 0


def main() -> int:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "A1.AIContinuityBridge.3"
            )
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="AI Continuity Bridge")
    parser.add_argument("--daemon", "--headless", action="store_true", dest="daemon")
    parser.add_argument("--mcp", action="store_true")
    parser.add_argument("--host", default="::1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--log-file", default="")
    args = parser.parse_args()

    if args.mcp:
        run_mcp_main()
        return 0
    if args.daemon:
        return run_daemon_mode(host=args.host, port=args.port, log_file=args.log_file)
    return launch_desktop_gui(host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
