"""Chạy việc nền (gọi API) không làm đơ giao diện + tải thumbnail."""
from __future__ import annotations

import hashlib
import threading

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal
from PySide6.QtGui import QImage

from ..config import app_dir

_alive: set = set()
_alive_lock = threading.Lock()


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)


class _Task(QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.signals = _Signals()
        self.setAutoDelete(False)

    def run(self):
        try:
            res = self.fn()
        except Exception as e:  # noqa: BLE001
            self.signals.failed.emit(str(e) or e.__class__.__name__)
        else:
            self.signals.done.emit(res)


def run_async(fn, on_done=None, on_error=None, pool: QThreadPool | None = None) -> None:
    """Chạy fn() ở thread nền; on_done/on_error được gọi lại trên thread giao diện."""
    t = _Task(fn)
    if on_done:
        t.signals.done.connect(on_done)
    if on_error:
        t.signals.failed.connect(on_error)

    def _cleanup(*_):
        with _alive_lock:
            _alive.discard(t)

    # dọn sau khi callback đã chạy trên thread giao diện
    t.signals.done.connect(_cleanup)
    t.signals.failed.connect(_cleanup)
    with _alive_lock:
        _alive.add(t)
    (pool or QThreadPool.globalInstance()).start(t)


class ThumbLoader(QObject):
    """Tải thumbnail ảnh/video từ Drive, cache ra ổ đĩa."""
    loaded = Signal(str, QImage)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(6)
        self.cache_dir = app_dir() / "thumbs"
        self.cache_dir.mkdir(exist_ok=True)
        self._pending: set[str] = set()
        self._failed: set[str] = set()

    def request(self, file_id: str, link: str, modified: str = "") -> None:
        if file_id in self._pending or file_id in self._failed:
            return
        self._pending.add(file_id)
        key = hashlib.md5(f"{file_id}{modified}".encode()).hexdigest()
        path = self.cache_dir / f"{key}.img"

        def job():
            data = None
            if path.exists():
                data = path.read_bytes()
            else:
                data = self.client.thumbnail_bytes(link)
                try:
                    path.write_bytes(data)
                except OSError:
                    pass
            img = QImage.fromData(data)
            if img.isNull():
                raise ValueError("bad image")
            return img

        def ok(img):
            self._pending.discard(file_id)
            self.loaded.emit(file_id, img)

        def fail(_msg):
            self._pending.discard(file_id)
            self._failed.add(file_id)

        run_async(job, ok, fail, self.pool)

    def clear_failed(self) -> None:
        self._failed.clear()
