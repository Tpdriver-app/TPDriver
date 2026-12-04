"""Thao tác hệ điều hành: tắt máy, mở thư mục."""
from __future__ import annotations

import os
import subprocess
import sys


def shutdown_computer() -> None:
    if sys.platform == "win32":
        subprocess.Popen(["shutdown", "/s", "/t", "5"], creationflags=0x08000000)  # CREATE_NO_WINDOW
    elif sys.platform == "darwin":
        subprocess.Popen(["osascript", "-e", 'tell application "System Events" to shut down'])
    else:
        subprocess.Popen(["systemctl", "poweroff"])


def open_path(path: str) -> None:
    """Mở thư mục/file bằng Explorer / Finder."""
    if not os.path.exists(path):
        path = os.path.dirname(path)
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def reveal_in_file_manager(path: str) -> None:
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        open_path(os.path.dirname(path))
