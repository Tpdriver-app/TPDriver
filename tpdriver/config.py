"""Cấu hình & đường dẫn dữ liệu của TP Driver."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

APP_NAME = "TP Driver"
APP_VERSION = "1.0.0"


def app_dir() -> Path:
    """Thư mục lưu cấu hình, token, trạng thái job (riêng cho từng hệ điều hành)."""
    override = os.environ.get("TPDRIVER_HOME")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


DEFAULTS: dict = {
    "download_dir": str(Path.home() / "Downloads" / APP_NAME),
    "parallel_files": 8,            # số file tải song song
    "segments_per_file": 4,         # số luồng cho 1 file lớn
    "segment_min_size_mb": 16,      # mỗi đoạn tối thiểu 16 MB (file >= 32 MB mới chia luồng)
    "bandwidth_mode": "auto",       # auto | limit | unlimited
    "bandwidth_limit_mbps": 20.0,   # MB/s khi mode = limit
    "auto_reserve_percent": 15,     # % băng thông chừa lại cho app khác (mode auto)
    "verify_md5": True,
    "google_export_format": "office",  # office | pdf  (cho Google Docs/Sheets/Slides)
    "shutdown_when_done": False,
    "view_mode": "grid",            # grid | list
    "theme": "system",              # system | light | dark
    "current_account": "",
    "recent_dirs": [],
}


class Settings:
    def __init__(self, path: Path | None = None):
        self.path = path or (app_dir() / "settings.json")
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self._data.update(json.load(f))
        except (OSError, ValueError):
            pass

    def get(self, key: str):
        with self._lock:
            return self._data.get(key, DEFAULTS.get(key))

    def set(self, key: str, value) -> None:
        with self._lock:
            self._data[key] = value
        self.save()

    def update(self, values: dict) -> None:
        with self._lock:
            self._data.update(values)
        self.save()

    def save(self) -> None:
        with self._lock:
            data = dict(self._data)
        write_json_atomic(self.path, data)


def write_json_atomic(path: Path, data) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default
