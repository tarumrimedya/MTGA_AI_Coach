"""MTG Arena AI Coach - 2-surecli Windows masaustu baslaticisi (pywebview UI + ayri --server sureci).

Neden 2 surec?
pywebview'in edgechromium WinForms/STA arayuz is parcacigi her HTTP isteginde Python GIL ister.
FastAPI/Uvicorn ve agir log taramasini ayri bir '--server' alt surecinde calistirmak,
arayuzun hicbir zaman '(Yanit Vermiyor)' durumuna dusmemesini garanti eder.
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import multiprocessing
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from ctypes import wintypes
from logging.handlers import RotatingFileHandler

# 1. PyInstaller multiprocessing fork-bomb korumasi EN BASTA olmali
if __name__ == "__main__":
    multiprocessing.freeze_support()


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


from app import paths, security  # noqa: E402

APP_TITLE = "MTG Arena AI Coach"
MUTEX_NAME = "Local\\MTGA_AI_Coach_SingleInstance_v1"
_mutex_handle = None


class _SecretScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            scrubbed = security.scrub_secrets(msg)
            if scrubbed != msg:
                record.msg = scrubbed
                record.args = ()
        except Exception:
            pass
        return True


class _LogStream:
    """--noconsole modunda sys.stdout/stderr=None cokmelerini onler."""

    def __init__(self, logger: logging.Logger, level: int):
        self._logger = logger
        self._level = level

    def write(self, data: str) -> int:
        if data and data.strip():
            self._logger.log(self._level, security.scrub_secrets(data.rstrip()))
        return len(data or "")

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def _setup_logging(tag: str = "ui") -> logging.Logger:
    paths.ensure_data_dir()
    logger = logging.getLogger(f"mtga_coach.{tag}")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(
            paths.LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter(f"%(asctime)s [{tag.upper()}] [%(levelname)s] %(message)s"))
        handler.addFilter(_SecretScrubFilter())
        logger.addHandler(handler)
    if sys.stdout is None:
        sys.stdout = _LogStream(logger, logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LogStream(logger, logging.ERROR)  # type: ignore[assignment]
    return logger


def _run_server_mode(port: int, parent_pid: int | None) -> None:
    """Alt surec: FastAPI + Uvicorn + arka plan log tarayici."""
    logger = _setup_logging("server")
    import uvicorn

    from app import coach
    from app import main as app_main

    config = uvicorn.Config(
        app_main.app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)

    def _graceful_shutdown() -> None:
        server.should_exit = True

    app_main.set_shutdown_callback(_graceful_shutdown)

    # Ebeveyn UI sureci kapandiginda veya olduruldugunde alt sunucuyu da otomatik kapat (yetim surec yok)
    if parent_pid and sys.platform == "win32":
        def _watch_parent() -> None:
            SYNCHRONIZE = 0x00100000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
            if not h_proc:
                return
            try:
                # WAIT_OBJECT_0 == 0 -> ebeveyn surec sonlandi
                while True:
                    res = kernel32.WaitForSingleObject(h_proc, 1000)
                    if res == 0:
                        logger.info("Ebeveyn UI sureci kapandi; sunucu sonlandiriliyor.")
                        server.should_exit = True
                        time.sleep(0.8)
                        try:
                            coach._EXECUTOR.shutdown(wait=False, cancel_futures=True)
                        except Exception:
                            pass
                        os._exit(0)
            finally:
                kernel32.CloseHandle(h_proc)

        threading.Thread(target=_watch_parent, name="parent-watchdog", daemon=True).start()

    try:
        server.run()
    except Exception as exc:
        logger.exception("Sunucu hatasi: %s", exc)
    finally:
        try:
            coach._EXECUTOR.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        for h in logger.handlers:
            try:
                h.flush()
            except Exception:
                pass


def _acquire_single_instance_mutex() -> bool:
    """64-bit guvenli Named Mutex. Zaten calisiyorsa mevcut pencereyi one getirir."""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    err = ctypes.get_last_error()
    if handle:
        _mutex_handle = handle
    if err == 183:  # ERROR_ALREADY_EXISTS
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, APP_TITLE)
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return False
    return True


def _pick_free_port(preferred: int = 8765) -> int:
    for port in (preferred, 0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port))
            return int(sock.getsockname()[1])
        except OSError:
            pass
        finally:
            sock.close()
    raise RuntimeError("Yerel sunucu icin bos port bulunamadi.")


def _wait_for_health(url: str, proc: subprocess.Popen, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.12)
    return False


def _stop_server_process(proc: subprocess.Popen, url: str, token: str, logger: logging.Logger) -> None:
    if proc.poll() is not None:
        return
    try:
        req = urllib.request.Request(
            f"{url}/api/system/shutdown",
            method="POST",
            headers={"X-App-Token": token},
        )
        with urllib.request.urlopen(req, timeout=1.2):
            pass
    except Exception:
        pass
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        logger.info("Alt sunucu terminate ediliyor (pid=%s)", proc.pid)
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _run_ui_mode() -> None:
    _enable_dpi_awareness()
    logger = _setup_logging("ui")
    if not _acquire_single_instance_mutex():
        logger.info("Uygulama zaten calisiyor; mevcut pencere one getirildi.")
        return

    port = _pick_free_port(8765)
    url = f"http://127.0.0.1:{port}"
    session_token = secrets.token_urlsafe(32)
    logger.info("MTG Arena AI Coach baslatiliyor (frozen=%s, data_dir=%s)", paths.IS_FROZEN, paths.APP_DATA_DIR)

    if paths.IS_FROZEN:
        cmd = [sys.executable, "--server", "--port", str(port), "--parent-pid", str(os.getpid())]
    else:
        cmd = [sys.executable, os.path.abspath(__file__), "--server", "--port", str(port), "--parent-pid", str(os.getpid())]

    child_env = os.environ.copy()
    child_env["MTGA_COACH_TOKEN"] = session_token
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    server_proc = subprocess.Popen(
        cmd,
        env=child_env,
        creationflags=creationflags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    if not _wait_for_health(url, server_proc, timeout=12.0):
        logger.error("Alt sunucu baslatilamadi (exit=%s).", server_proc.poll())
        _stop_server_process(server_proc, url, session_token, logger)
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(
                None,
                "Yerel sunucu başlatılamadı. Ayrıntılar için app.log dosyasını kontrol edin.",
                APP_TITLE,
                0x10,
            )
        return

    logger.info("SERVER_READY %s", url)

    used_webview = False
    try:
        import webview

        paths.WEBVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        window_holder: dict = {"win": None}

        class _DesktopApi:
            def pick_mtga_dir(self) -> str | None:
                win = window_holder.get("win")
                if win is None:
                    return None
                try:
                    res = win.create_file_dialog(webview.FOLDER_DIALOG)
                    if res and len(res) > 0:
                        return str(res[0])
                except Exception as exc:
                    logger.warning("Klasor secici hatasi: %s", exc)
                return None

        window = webview.create_window(
            APP_TITLE,
            url=url,
            width=1360,
            height=860,
            min_size=(960, 620),
            background_color="#0b0f14",
            text_select=True,
            js_api=_DesktopApi(),
        )
        window_holder["win"] = window
        used_webview = True
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(paths.WEBVIEW_CACHE_DIR),
            debug=False,
        )
    except Exception as exc:
        logger.warning("pywebview/WebView2 baslatilamadi (%s); varsayilan tarayiciya geciliyor.", exc)
        webbrowser.open(url)
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(
                None,
                f"MTG Arena AI Coach varsayılan tarayıcınızda açıldı:\n{url}\n\n"
                "Uygulamayı kapatmak için bu penceredeki Tamam butonuna basın.",
                APP_TITLE,
                0x40,
            )
    finally:
        logger.info("Kapatiliyor (webview=%s)...", used_webview)
        _stop_server_process(server_proc, url, session_token, logger)
        for h in logger.handlers:
            try:
                h.flush()
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--parent-pid", type=int, default=0)
    args, _ = parser.parse_known_args()

    if args.server:
        _run_server_mode(args.port, args.parent_pid or None)
    else:
        _run_ui_mode()


if __name__ == "__main__":
    main()
