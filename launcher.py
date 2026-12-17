from __future__ import annotations

import ctypes
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import streamlit.web.cli as stcli


def bundled_root() -> Path:
    """Locate app.py in source and PyInstaller one-file mode."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def find_free_port(start: int = 8501, stop: int = 8520) -> int:
    for port in range(start, stop):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("هیچ درگاه آزادی بین 8501 تا 8519 پیدا نشد. برنامه دیگری را ببندید و دوباره اجرا کنید.")


def open_browser_when_ready(port: int) -> None:
    url = f"http://127.0.0.1:{port}"
    health_url = f"{url}/_stcore/health"
    for _ in range(90):
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as response:
                if response.status == 200:
                    webbrowser.open(url, new=2)
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(1)


def main() -> None:
    app_script = bundled_root() / "app.py"
    if not app_script.exists():
        raise FileNotFoundError(f"فایل برنامه پیدا نشد: {app_script}")

    port = find_free_port()
    threading.Thread(target=open_browser_when_ready, args=(port,), daemon=True).start()

    # Local-only binding: the dashboard is accessible only from this PC.
    sys.argv = [
        "streamlit", "run", str(app_script),
        "--server.address=127.0.0.1",
        f"--server.port={port}",
        "--server.headless=true",
        "--global.developmentMode=false",
        "--server.fileWatcherType=none",
        "--browser.gatherUsageStats=false",
    ]
    stcli.main()


def report_fatal_error(exc: BaseException) -> None:
    message = f"{type(exc).__name__}: {exc}"
    try:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        log_dir = base / "ZAREX_TRADER" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "launcher.log"
        log_file.write_text(traceback.format_exc(), encoding="utf-8")
        message += f"\n\nگزارش خطا ذخیره شد:\n{log_file}"
    except OSError:
        pass

    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "ZAREX TRADER - خطا", 0x10)
    else:
        print(message, file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report_fatal_error(exc)
