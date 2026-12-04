"""Giới hạn & tự tối ưu băng thông dùng chung cho mọi luồng tải."""
from __future__ import annotations

import collections
import threading
import time


class RateMeter:
    """Đo tốc độ trung bình trong cửa sổ trượt."""

    def __init__(self, window: float = 3.0):
        self.window = window
        self._lock = threading.Lock()
        self._samples: collections.deque = collections.deque()
        self._sum = 0

    def add(self, n: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, n))
            self._sum += n
            self._trim(now)

    def _trim(self, now: float) -> None:
        while self._samples and now - self._samples[0][0] > self.window:
            self._sum -= self._samples.popleft()[1]

    def rate(self) -> float:
        now = time.monotonic()
        with self._lock:
            self._trim(now)
            if not self._samples:
                return 0.0
            span = max(1.0, min(self.window, now - self._samples[0][0]))
            return self._sum / span


class RateLimiter:
    """Token bucket. limit = None → không giới hạn."""

    def __init__(self, limit_bps: float | None = None):
        self._lock = threading.Lock()
        self._limit = limit_bps
        self._tokens = 0.0
        self._last = time.monotonic()
        self.meter = RateMeter()

    @property
    def limit(self) -> float | None:
        return self._limit

    def set_limit(self, limit_bps: float | None) -> None:
        with self._lock:
            self._limit = limit_bps if (limit_bps and limit_bps > 0) else None
            self._tokens = 0.0
            self._last = time.monotonic()

    def consume(self, n: int, stop: threading.Event | None = None) -> None:
        self.meter.add(n)
        with self._lock:
            limit = self._limit
            if limit is None:
                return
            now = time.monotonic()
            burst = max(limit * 0.5, 256 * 1024)
            self._tokens = min(burst, self._tokens + (now - self._last) * limit)
            self._last = now
            self._tokens -= n
            wait = -self._tokens / limit if self._tokens < 0 else 0.0
        end = time.monotonic() + wait
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            if stop is not None and stop.is_set():
                return
            time.sleep(min(0.1, left))


class AutoBandwidth(threading.Thread):
    """Chế độ 'Tự động': đo tốc độ tối đa của đường truyền rồi chỉ dùng (100 - reserve)%,
    chừa phần còn lại cho các app khác (xem phim, họp online...) không bị lag.
    Cứ mỗi `reprobe_every` giây sẽ đo lại vì mạng có thể thay đổi."""

    def __init__(self, limiter: RateLimiter, reserve_percent: float = 15,
                 probe_seconds: float = 8, reprobe_every: float = 90):
        super().__init__(daemon=True, name="AutoBandwidth")
        self.limiter = limiter
        self.reserve = max(0.0, min(80.0, float(reserve_percent))) / 100
        self.probe_seconds = probe_seconds
        self.reprobe_every = reprobe_every
        self._stop_ev = threading.Event()
        self.measured_peak = 0.0
        self.active = threading.Event()  # chỉ đo khi đang có tải

    def stop(self) -> None:
        self._stop_ev.set()

    def run(self) -> None:
        while not self._stop_ev.is_set():
            if not self.active.wait(1.0):
                continue
            # Pha đo: bỏ giới hạn, lấy tốc độ cao nhất
            self.limiter.set_limit(None)
            peak = 0.0
            t_end = time.monotonic() + self.probe_seconds
            while time.monotonic() < t_end and not self._stop_ev.is_set():
                time.sleep(0.5)
                peak = max(peak, self.limiter.meter.rate())
            if peak > 64 * 1024:
                self.measured_peak = peak
                self.limiter.set_limit(peak * (1 - self.reserve))
            # Giữ giới hạn cho tới lần đo lại
            t_next = time.monotonic() + self.reprobe_every
            while time.monotonic() < t_next and not self._stop_ev.is_set() and self.active.is_set():
                time.sleep(0.5)
