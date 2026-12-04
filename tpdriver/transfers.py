"""Engine tải xuống / tải lên của TP Driver.

- Tải nguyên cấu trúc thư mục, không nén ZIP.
- Đánh số file trùng tên "... (1)", giữ cả thư mục rỗng.
- Đa luồng: nhiều file song song + chia nhỏ file lớn thành nhiều đoạn (HTTP Range).
- Resume: mỗi file đang tải có file .tpdpart + .tpdpart.json ghi tiến độ từng đoạn;
  tạm dừng / rớt mạng / tắt app rồi mở lại đều tải tiếp, không tải lại từ đầu.
- Kiểm tra kích thước & MD5 sau khi tải; sai thì tự tải lại.
- Huỷ tức thì: đóng ngay mọi kết nối đang mở.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import mimetypes
import os
import shutil
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable

import requests

from .config import Settings, app_dir, read_json, write_json_atomic
from .drive import (
    EXPORT_OFFICE,
    EXPORT_PDF,
    FOLDER_MIME,
    GOOGLE_APPS_PREFIX,
    RETRYABLE_REASONS,
    SHORTCUT_MIME,
    Cancelled,
    DriveClient,
    DriveError,
    human_size,
)
from .fsutil import NameAllocator, fs, sanitize_name
from .ratelimit import AutoBandwidth, RateLimiter, RateMeter

QUEUED, PLANNING, RUNNING, PAUSED, DONE, ERROR, CANCELLED = (
    "queued", "planning", "running", "paused", "done", "error", "cancelled")
STATE_LABEL = {
    QUEUED: "Đang chờ", PLANNING: "Đang quét", RUNNING: "Đang chạy", PAUSED: "Tạm dừng",
    DONE: "Hoàn tất", ERROR: "Lỗi", CANCELLED: "Đã huỷ",
}
CHUNK = 256 * 1024
UPLOAD_CHUNK = 32 * 1024 * 1024  # bội số của 256 KB theo yêu cầu của Drive; khúc lớn = ít độ trễ
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini", ".localized"}
PERMANENT_STATUS = {400, 403, 404, 410}


def jobs_dir() -> Path:
    d = app_dir() / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def md5_file(path: Path, stop: threading.Event | None = None) -> str:
    h = hashlib.md5()
    with open(fs(path), "rb") as f:
        while True:
            if stop is not None and stop.is_set():
                raise Cancelled()
            b = f.read(4 * 1024 * 1024)
            if not b:
                return h.hexdigest()
            h.update(b)


def _parse_time(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _rfc3339(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _is_network_error(e: BaseException) -> bool:
    if isinstance(e, requests.RequestException):
        return True
    if isinstance(e, DriveError):
        return e.status == 0 or e.status >= 500 or e.status == 429 or e.reason in RETRYABLE_REASONS
    return False


def _sleep(seconds: float, stop: threading.Event) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stop.is_set():
            raise Cancelled()
        time.sleep(max(0.0, min(0.2, end - time.monotonic())))


# =====================================================================
class Job:
    kind = "job"

    def __init__(self, manager: "TransferManager", job_id: str | None = None, title: str = ""):
        self.manager = manager
        self.account: str = manager.current_account   # tài khoản Google dùng cho job này
        self.settings: Settings = manager.settings
        self.id = job_id or uuid.uuid4().hex[:12]
        self.title = title
        self.state = QUEUED
        self.message = ""
        self.plan: dict | None = None
        self.total_bytes = 0
        self.done_bytes = 0
        self.files_total = 0
        self.files_done = 0
        self.files_failed = 0
        self.errors: list[str] = []
        self.created = time.time()
        self.finished_at: float | None = None
        self.stop_event = threading.Event()
        self.cancelled = False
        self.meter = RateMeter(window=4.0)
        self._lock = threading.RLock()
        self._active: set = set()
        self._progress: dict[int, int] = {}
        self._last_plan_save = 0.0
        self.thread: threading.Thread | None = None

    @property
    def client(self) -> DriveClient:
        return self.manager.client_for(self.account)

    # ----- điều khiển -----
    def request_stop(self, cancel: bool = False) -> None:
        if cancel:
            self.cancelled = True
        self.stop_event.set()
        with self._lock:
            active = list(self._active)
        for r in active:  # đóng kết nối ngay → huỷ tức thì
            try:
                r.close()
            except Exception:
                pass

    def _track(self, resp) -> None:
        with self._lock:
            self._active.add(resp)

    def _untrack(self, resp) -> None:
        with self._lock:
            self._active.discard(resp)
        try:
            resp.close()
        except Exception:
            pass

    def _add_error(self, text: str) -> None:
        with self._lock:
            self.errors.append(text)
            del self.errors[:-300]

    def _set_progress(self, idx: int, value: int) -> None:
        with self._lock:
            delta = value - self._progress.get(idx, 0)
            self._progress[idx] = value
            self.done_bytes += delta

    def _add_progress(self, idx: int, n: int) -> None:
        with self._lock:
            self._progress[idx] = self._progress.get(idx, 0) + n
            self.done_bytes += n
        self.meter.add(n)

    # ----- lưu trạng thái -----
    @property
    def plan_path(self) -> Path:
        return jobs_dir() / f"{self.id}.json"

    def save_plan(self, force: bool = False) -> None:
        if self.plan is None:
            return
        now = time.monotonic()
        if not force and now - self._last_plan_save < 5:
            return
        self._last_plan_save = now
        with self._lock:
            text = json.dumps(self.plan, ensure_ascii=False)
        tmp = self.plan_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, self.plan_path)

    def load_plan(self) -> None:
        self.plan = read_json(self.plan_path)

    def delete_plan(self) -> None:
        try:
            self.plan_path.unlink()
        except OSError:
            pass

    def to_json(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state,
                "account": self.account, "message": self.message, "created": self.created, "finished_at": self.finished_at,
                "total_bytes": self.total_bytes, "done_bytes": self.done_bytes,
                "files_total": self.files_total, "files_done": self.files_done,
                "files_failed": self.files_failed, "errors": self.errors[-50:]}

    def _restore_common(self, d: dict) -> None:
        self.account = d.get("account", self.account)
        self.state = d.get("state", PAUSED)
        self.message = d.get("message", "")
        self.created = d.get("created", time.time())
        self.finished_at = d.get("finished_at")
        self.total_bytes = d.get("total_bytes", 0)
        self.done_bytes = d.get("done_bytes", 0)
        self.files_total = d.get("files_total", 0)
        self.files_done = d.get("files_done", 0)
        self.files_failed = d.get("files_failed", 0)
        self.errors = d.get("errors", [])

    def snapshot(self) -> dict:
        speed = self.meter.rate() if self.state in (RUNNING, PLANNING) else 0.0
        remaining = max(0, self.total_bytes - self.done_bytes)
        eta = remaining / speed if speed > 1 else None
        return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state,
                "state_label": STATE_LABEL.get(self.state, self.state), "message": self.message,
                "total": self.total_bytes, "done": self.done_bytes, "speed": speed, "eta": eta,
                "files_total": self.files_total, "files_done": self.files_done,
                "files_failed": self.files_failed, "errors": list(self.errors[-20:]),
                "location": self.location(), "account": self.account}

    def location(self) -> str:
        return ""

    # ----- vòng đời -----
    def execute(self) -> None:
        """Chạy trong thread riêng do TransferManager tạo."""
        self.stop_event.clear()
        self.cancelled = False
        try:
            self.run()
            if self.stop_event.is_set():
                raise Cancelled()
            self.state = DONE
            self.finished_at = time.time()
            if self.files_failed:
                self.message = f"Xong, {self.files_failed} file lỗi – bấm 'Thử lại' để tải bù"
            elif not self.message:
                self.message = "Hoàn tất"
        except Cancelled:
            if self.cancelled:
                self.on_cancel_cleanup()
                self.state = CANCELLED
                self.message = "Đã huỷ"
            else:
                self.state = PAUSED
                self.message = "Tạm dừng – bấm Tiếp tục để tải nối"
        except Exception as e:  # lỗi bất ngờ: giữ trạng thái để tiếp tục sau
            self.state = ERROR
            self.message = str(e)
            self._add_error(traceback.format_exc(limit=3))
        finally:
            try:
                self.save_plan(force=True)
            except Exception:
                pass

    def run(self) -> None:
        raise NotImplementedError

    def on_cancel_cleanup(self) -> None:
        pass

    def retry_failed(self) -> None:
        if not self.plan:
            return
        with self._lock:
            for t in self.plan.get("files", []):
                if t["status"] == "error":
                    t["status"] = "pending"
                    t["error"] = ""
            self.errors.clear()


# =====================================================================
class DownloadJob(Job):
    kind = "download"

    def __init__(self, manager, source_id: str = "", resource_key: str | None = None,
                 dest_dir: str = "", job_id: str | None = None, title: str = ""):
        super().__init__(manager, job_id, title)
        self.source_id = source_id
        self.resource_key = resource_key
        self.dest_dir = dest_dir
        self.root_name: str | None = None
        self.export_format = self.settings.get("google_export_format")

    @property
    def root(self) -> Path:
        return Path(self.dest_dir)

    def location(self) -> str:
        if self.root_name:
            return str(Path(self.dest_dir) / self.root_name)
        return self.dest_dir

    def to_json(self) -> dict:
        d = super().to_json()
        d.update(source_id=self.source_id, resource_key=self.resource_key, dest_dir=self.dest_dir,
                 root_name=self.root_name, export_format=self.export_format)
        return d

    @classmethod
    def from_json(cls, manager, d: dict) -> "DownloadJob":
        j = cls(manager, d["source_id"], d.get("resource_key"), d["dest_dir"], d["id"], d.get("title", ""))
        j._restore_common(d)
        j.root_name = d.get("root_name")
        j.export_format = d.get("export_format", "office")
        return j

    # ----- quét thư mục -----
    def _export_for(self, mime: str):
        table = EXPORT_PDF if self.export_format == "pdf" else EXPORT_OFFICE
        return table.get(mime)

    def _file_task(self, f: dict, name: str, rel: str) -> dict:
        return {"i": 0, "id": f["id"], "rel": rel, "name": name,
                "size": int(f["size"]) if f.get("size") is not None else None,
                "md5": f.get("md5Checksum"), "mtime": f.get("modifiedTime"),
                "export": None, "status": "pending", "error": "", "note": ""}

    def _make_plan(self) -> None:
        self.state = PLANNING
        self.message = "Đang quét danh sách file..."
        self.total_bytes = 0
        self.files_total = 0
        self.client.add_resource_key(self.source_id, self.resource_key)
        root = self.client.get(self.source_id)
        if root.get("mimeType") == SHORTCUT_MIME:
            sd = root.get("shortcutDetails", {})
            self.client.add_resource_key(sd.get("targetId"), sd.get("targetResourceKey"))
            root = self.client.get(sd["targetId"])
        self.title = self.title or root["name"]
        folders: list[str] = []
        files: list[dict] = []
        skipped: list[str] = []
        stop = self.stop_event

        def add_file(f: dict, alloc: NameAllocator, rel_dir: str) -> None:
            mime = f.get("mimeType", "")
            if mime.startswith(GOOGLE_APPS_PREFIX):
                ex = self._export_for(mime)
                if not ex:
                    skipped.append(f"{rel_dir}/{f['name']} (loại {mime.rsplit('.', 1)[-1]} không tải được)")
                    return
                base = f["name"]
                if not base.lower().endswith(ex[1]):
                    base += ex[1]
                name = alloc.allocate(base)
                t = self._file_task(f, name, f"{rel_dir}/{name}" if rel_dir else name)
                t["size"] = None
                t["md5"] = None
                t["export"] = ex[0]
            else:
                name = alloc.allocate(f["name"])
                t = self._file_task(f, name, f"{rel_dir}/{name}" if rel_dir else name)
                if t["size"] is None:
                    t["size"] = 0
            files.append(t)
            self.files_total = len(files)
            self.total_bytes += t["size"] or 0
            self.message = f"Đang quét: {len(files)} file, {human_size(self.total_bytes)}"

        if root.get("mimeType") != FOLDER_MIME:
            self.root_name = ""
            add_file(root, NameAllocator(), "")
        else:
            self.root_name = sanitize_name(root["name"])
            folders.append(self.root_name)
            visited = {root["id"]}
            queue = [(root["id"], self.root_name)]
            while queue:
                if stop.is_set():
                    raise Cancelled()
                fid, rel = queue.pop(0)
                children = self.client.list_children(fid, stop=stop, order_by="createdTime")
                children.sort(key=lambda c: (c.get("createdTime", ""), c["id"]))
                alloc = NameAllocator()
                for c in children:
                    if c.get("mimeType") == SHORTCUT_MIME:
                        sd = c.get("shortcutDetails") or {}
                        tid = sd.get("targetId")
                        if not tid:
                            continue
                        self.client.add_resource_key(tid, sd.get("targetResourceKey"))
                        if sd.get("targetMimeType") == FOLDER_MIME:
                            c = {"id": tid, "name": c["name"], "mimeType": FOLDER_MIME}
                        else:
                            try:
                                target = self.client.get(tid)
                            except DriveError as e:
                                skipped.append(f"{rel}/{c['name']} (lối tắt hỏng: {e})")
                                continue
                            target["name"] = c["name"]
                            c = target
                    if c.get("mimeType") == FOLDER_MIME:
                        if c["id"] in visited:  # lối tắt vòng lặp
                            continue
                        visited.add(c["id"])
                        name = alloc.allocate(c["name"])
                        folders.append(f"{rel}/{name}")
                        queue.append((c["id"], f"{rel}/{name}"))
                    else:
                        add_file(c, alloc, rel)
        for i, t in enumerate(files):
            t["i"] = i
        self.plan = {"folders": folders, "files": files, "skipped": skipped}
        for s in skipped:
            self._add_error("Bỏ qua: " + s)
        self.save_plan(force=True)
        self.manager.save()

    # ----- tải -----
    def run(self) -> None:
        if self.plan is None and self.plan_path.exists():
            self.load_plan()
        if self.plan is None:
            self._make_plan()
        self.state = RUNNING
        files = self.plan["files"]
        root = self.root
        for rel in self.plan["folders"]:
            os.makedirs(fs(root / rel), exist_ok=True)
        if not files and not self.plan["folders"]:
            self.message = "Thư mục trống"
            return

        # tính lại tiến độ (sau khi resume)
        with self._lock:
            self._progress.clear()
            self.done_bytes = 0
            self.total_bytes = 0
            self.files_done = self.files_failed = 0
            self.files_total = len(files)
            for t in files:
                if t["status"] == "error":  # thử lại các file lỗi lần trước
                    t["status"] = "pending"
                    t["error"] = ""
                size = t["size"] or 0
                self.total_bytes += size
                if t["status"] == "done":
                    self._progress[t["i"]] = size
                    self.done_bytes += size
                    self.files_done += 1
                else:
                    meta = read_json(Path(fs(root / (t["rel"] + ".tpdpart.json"))))
                    if meta and meta.get("size") == t["size"]:
                        got = sum(s[2] for s in meta.get("segs", []))
                        self._progress[t["i"]] = got
                        self.done_bytes += got

        # kiểm tra dung lượng trống
        need = self.total_bytes - self.done_bytes
        try:
            free = shutil.disk_usage(fs(root)).free
        except OSError:
            free = None
        if free is not None and need > free - 50 * 1024 * 1024:
            raise RuntimeError(f"Ổ đĩa không đủ chỗ: cần thêm {human_size(need)}, còn trống {human_size(free)}")

        self.message = ""
        # file lớn chạy trước để không bị "đuôi" dài ở cuối (file nhỏ lấp chỗ trống song song)
        pending = sorted((t for t in files if t["status"] != "done"), key=lambda t: -(t["size"] or 0))
        workers = max(1, int(self.settings.get("parallel_files")))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dl") as ex:
            futs = [ex.submit(self._safe_file, t) for t in pending]
            while futs:
                done, not_done = wait(futs, timeout=0.5)
                futs = list(not_done)
                self.save_plan()
                if self.stop_event.is_set():
                    for f in futs:
                        f.cancel()
                    wait(futs)
                    break
        if self.stop_event.is_set():
            raise Cancelled()

    def _safe_file(self, t: dict) -> None:
        if self.stop_event.is_set():
            return
        try:
            self._download_file(t)
            with self._lock:
                t["status"] = "done"
                t["error"] = ""
                self.files_done += 1
        except Cancelled:
            return
        except Exception as e:
            if self.stop_event.is_set():
                return
            with self._lock:
                t["status"] = "error"
                t["error"] = str(e)
                self.files_failed += 1
            self._add_error(f"{t['rel']}: {e}")

    def _download_file(self, t: dict) -> None:
        final = self.root / t["rel"]
        if t["export"]:
            self._download_export(t, final)
            return
        size = int(t["size"] or 0)
        verify = bool(self.settings.get("verify_md5")) and bool(t.get("md5"))
        stop = self.stop_event

        # File đã có sẵn & đúng → bỏ qua (tải bù những file còn thiếu)
        if os.path.exists(fs(final)) and os.path.getsize(fs(final)) == size:
            if not verify or md5_file(final, stop) == t["md5"]:
                t["note"] = "đã có sẵn"
                self._set_progress(t["i"], size)
                return

        part = final.with_name(final.name + ".tpdpart")
        meta_p = final.with_name(final.name + ".tpdpart.json")
        for attempt in range(3):
            ctx: dict = {}
            if size == 0:
                open(fs(part), "wb").close()
            else:
                segs = self._load_segments(t, part, meta_p, size)
                self._set_progress(t["i"], sum(s[2] for s in segs))
                saver = _MetaSaver(meta_p, {"size": size, "md5": t.get("md5"), "segs": segs})
                todo = [s for s in segs if s[2] < s[1] - s[0] + 1]
                ctx = {"md5": hashlib.md5() if (len(segs) == 1 and segs[0][2] == 0) else None}
                if len(todo) <= 1:
                    for s in todo:
                        self._run_segment(t, part, s, saver, ctx)
                else:
                    errs: list[BaseException] = []
                    threads = [threading.Thread(target=self._seg_thread, args=(t, part, s, saver, errs),
                                                daemon=True) for s in todo]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join()
                    if errs:
                        saver.save(force=True)
                        raise errs[0]
                saver.save(force=True)
            if stop.is_set():
                raise Cancelled()
            real = os.path.getsize(fs(part))
            if real != size:
                self._discard(part, meta_p, t)
                if attempt < 2:
                    continue
                raise DriveError(f"Sai kích thước ({real} ≠ {size})")
            if verify:
                self.message = ""
                got = ctx["md5"].hexdigest() if (size and ctx.get("md5") is not None) else md5_file(part, stop)
                if got != t["md5"]:
                    self._discard(part, meta_p, t)
                    if attempt < 2:
                        self._add_error(f"{t['rel']}: sai MD5, đang tải lại")
                        continue
                    raise DriveError("Sai mã MD5 sau 3 lần tải")
            os.replace(fs(part), fs(final))
            try:
                os.remove(fs(meta_p))
            except OSError:
                pass
            mt = _parse_time(t.get("mtime"))
            if mt:
                try:
                    os.utime(fs(final), (mt, mt))
                except OSError:
                    pass
            return

    def _discard(self, part: Path, meta_p: Path, t: dict) -> None:
        for p in (part, meta_p):
            try:
                os.remove(fs(p))
            except OSError:
                pass
        self._set_progress(t["i"], 0)

    def _load_segments(self, t: dict, part: Path, meta_p: Path, size: int) -> list[list[int]]:
        meta = read_json(Path(fs(meta_p)))
        if (meta and meta.get("size") == size and meta.get("md5") == t.get("md5")
                and os.path.exists(fs(part)) and os.path.getsize(fs(part)) == size):
            return meta["segs"]
        n_max = max(1, int(self.settings.get("segments_per_file")))
        min_seg = max(1, int(self.settings.get("segment_min_size_mb"))) * 1024 * 1024
        n = 1 if size < min_seg * 2 else min(n_max, size // min_seg)
        step = size // n
        segs = []
        for k in range(n):
            start = k * step
            end = size - 1 if k == n - 1 else (k + 1) * step - 1
            segs.append([start, end, 0])
        with open(fs(part), "wb") as f:  # cấp sẵn dung lượng
            f.truncate(size)
        write_json_atomic(Path(fs(meta_p)), {"size": size, "md5": t.get("md5"), "segs": segs})
        return segs

    def _seg_thread(self, t, part, seg, saver, errs) -> None:
        try:
            self._run_segment(t, part, seg, saver)
        except BaseException as e:  # noqa: BLE001
            errs.append(e)

    def _run_segment(self, t: dict, part: Path, seg: list[int], saver: "_MetaSaver", ctx: dict | None = None) -> None:
        stop = self.stop_event
        start, end = seg[0], seg[1]
        length = end - start + 1
        fails = 0
        limiter = self.manager.dl_limiter
        while seg[2] < length:
            if stop.is_set():
                raise Cancelled()
            pos = start + seg[2]
            got_any = False
            try:
                resp = self.client.media_response(t["id"], pos, end, stop=stop)
                self._track(resp)
                try:
                    skip = pos if (resp.status_code == 200 and pos > 0) else 0
                    with open(fs(part), "r+b", buffering=0) as f:
                        f.seek(pos)
                        for chunk in resp.iter_content(CHUNK):
                            if stop.is_set():
                                raise Cancelled()
                            if skip:
                                if len(chunk) <= skip:
                                    skip -= len(chunk)
                                    continue
                                chunk = chunk[skip:]
                                skip = 0
                            left = length - seg[2]
                            if len(chunk) > left:
                                chunk = chunk[:left]
                            limiter.consume(len(chunk), stop)
                            f.write(chunk)
                            if ctx is not None and ctx.get("md5") is not None:
                                ctx["md5"].update(chunk)
                            seg[2] += len(chunk)
                            got_any = True
                            self._add_progress(t["i"], len(chunk))
                            saver.save()
                            if seg[2] >= length:
                                break
                finally:
                    self._untrack(resp)
                if not got_any:
                    raise DriveError("Server không trả dữ liệu")
                fails = 0
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                if stop.is_set():
                    raise Cancelled() from e
                if isinstance(e, DriveError) and e.status in PERMANENT_STATUS and e.reason not in RETRYABLE_REASONS:
                    if e.reason == "downloadQuotaExceeded":
                        raise DriveError("File vượt hạn mức tải của Google (thử lại sau 24h, "
                                         "hoặc tạo bản sao vào Drive của bạn rồi tải)") from e
                    raise
                if isinstance(e, OSError) and not isinstance(e, requests.RequestException):
                    raise  # lỗi ổ đĩa (đầy, không có quyền...)
                if got_any:
                    fails = 0
                fails += 1
                if fails > 40:
                    raise DriveError(f"Mất kết nối quá lâu: {e}") from e
                saver.save(force=True)
                _sleep(min(30.0, 2 ** min(fails, 5)), stop)

    def _download_export(self, t: dict, final: Path) -> None:
        stop = self.stop_event
        if os.path.exists(fs(final)) and os.path.getsize(fs(final)) > 0:
            t["note"] = "đã có sẵn"
            return
        part = final.with_name(final.name + ".tpdpart")
        fails = 0
        while True:
            written = 0
            try:
                resp = self.client.export_response(t["id"], t["export"], stop=stop)
                self._track(resp)
                try:
                    with open(fs(part), "wb", buffering=0) as f:
                        for chunk in resp.iter_content(CHUNK):
                            if stop.is_set():
                                raise Cancelled()
                            self.manager.dl_limiter.consume(len(chunk), stop)
                            f.write(chunk)
                            written += len(chunk)
                            with self._lock:
                                self.total_bytes += len(chunk)
                            self._add_progress(t["i"], len(chunk))
                finally:
                    self._untrack(resp)
                os.replace(fs(part), fs(final))
                t["size"] = written
                return
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                if stop.is_set():
                    raise Cancelled() from e
                with self._lock:
                    self.total_bytes -= written
                self._set_progress(t["i"], 0)
                if not _is_network_error(e):
                    raise
                fails += 1
                if fails > 10:
                    raise
                _sleep(min(30.0, 2 ** fails), stop)

    def on_cancel_cleanup(self) -> None:
        if not self.plan:
            self.delete_plan()
            return
        for t in self.plan.get("files", []):
            if t["status"] != "done":
                final = self.root / t["rel"]
                for suffix in (".tpdpart", ".tpdpart.json"):
                    try:
                        os.remove(fs(final.with_name(final.name + suffix)))
                    except OSError:
                        pass
        self.delete_plan()
        self.plan = None


class _MetaSaver:
    """Ghi tiến độ các đoạn ra .tpdpart.json tối đa 1 lần/giây (dùng chung cho các luồng của 1 file)."""

    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data
        self._lock = threading.Lock()
        self._last = time.monotonic()

    def save(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < 1.0:
            return
        with self._lock:
            self._last = now
            try:
                write_json_atomic(Path(fs(self.path)), {"size": self.data["size"], "md5": self.data["md5"],
                                                        "segs": [list(s) for s in self.data["segs"]]})
            except OSError:
                pass


# =====================================================================
class UploadJob(Job):
    kind = "upload"

    def __init__(self, manager, sources: list[str] | None = None, parent_id: str = "",
                 parent_name: str = "", job_id: str | None = None, title: str = ""):
        super().__init__(manager, job_id, title)
        self.sources = sources or []
        self.parent_id = parent_id
        self.parent_name = parent_name
        if not self.title and self.sources:
            first = os.path.basename(os.path.normpath(self.sources[0]))
            self.title = first if len(self.sources) == 1 else f"{first} và {len(self.sources) - 1} mục khác"

    def location(self) -> str:
        return f"Drive: {self.parent_name}"

    def to_json(self) -> dict:
        d = super().to_json()
        d.update(sources=self.sources, parent_id=self.parent_id, parent_name=self.parent_name)
        return d

    @classmethod
    def from_json(cls, manager, d: dict) -> "UploadJob":
        j = cls(manager, d["sources"], d["parent_id"], d.get("parent_name", ""), d["id"], d.get("title", ""))
        j._restore_common(d)
        return j

    def _make_plan(self) -> None:
        self.state = PLANNING
        folders: list[str] = []
        files: list[dict] = []
        total = 0
        for src in self.sources:
            src = os.path.normpath(src)
            base = os.path.dirname(src)
            if os.path.isdir(src):
                for dirpath, dirnames, filenames in os.walk(src):
                    if self.stop_event.is_set():
                        raise Cancelled()
                    dirnames.sort()
                    folders.append(os.path.relpath(dirpath, base))
                    for fn in sorted(filenames):
                        if fn.lower() in JUNK_FILES:
                            continue
                        p = os.path.join(dirpath, fn)
                        if os.path.islink(p):
                            continue
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        files.append({"local": p, "rel_dir": os.path.relpath(dirpath, base), "name": fn,
                                      "size": st.st_size, "mtime": st.st_mtime})
                        total += st.st_size
                        self.message = f"Đang quét: {len(files)} file"
            elif os.path.isfile(src):
                st = os.stat(src)
                files.append({"local": src, "rel_dir": ".", "name": os.path.basename(src),
                              "size": st.st_size, "mtime": st.st_mtime})
                total += st.st_size
        for i, f in enumerate(files):
            f.update(i=i, status="pending", error="", note="", session="", drive_id="")
        self.plan = {"folders": folders, "folder_ids": {".": self.parent_id}, "files": files}
        self.files_total = len(files)
        self.total_bytes = total
        self.save_plan(force=True)
        self.manager.save()

    def run(self) -> None:
        if self.plan is None and self.plan_path.exists():
            self.load_plan()
        if self.plan is None:
            self._make_plan()
        self.state = RUNNING
        plan = self.plan
        ids: dict = plan["folder_ids"]
        # 1) tạo cây thư mục (dùng lại thư mục cùng tên nếu đã có → không bị nhân đôi)
        for rel in plan["folders"]:
            if rel in ids:
                continue
            if self.stop_event.is_set():
                raise Cancelled()
            parent_rel = os.path.dirname(rel) or "."
            parent_id = ids[parent_rel]
            name = os.path.basename(rel)
            self.message = f"Tạo thư mục {name}"
            existing = self.client.find_child(name, parent_id, folder=True)
            ids[rel] = existing[0]["id"] if existing else self.client.create_folder(name, parent_id)["id"]
            self.save_plan()
        self.message = ""
        files = plan["files"]
        with self._lock:
            self._progress.clear()
            self.done_bytes = 0
            self.files_done = self.files_failed = 0
            self.total_bytes = sum(f["size"] for f in files)
            for f in files:
                if f["status"] == "error":
                    f["status"] = "pending"
                    f["error"] = ""
                if f["status"] == "done":
                    self._progress[f["i"]] = f["size"]
                    self.done_bytes += f["size"]
                    self.files_done += 1
        pending = sorted((f for f in files if f["status"] != "done"), key=lambda f: -f["size"])
        workers = max(1, min(6, int(self.settings.get("parallel_files"))))
        self._existing: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ul") as ex:
            futs = [ex.submit(self._safe_upload, f) for f in pending]
            while futs:
                _, not_done = wait(futs, timeout=0.5)
                futs = list(not_done)
                self.save_plan()
                if self.stop_event.is_set():
                    for fu in futs:
                        fu.cancel()
                    wait(futs)
                    break
        if self.stop_event.is_set():
            raise Cancelled()

    def _safe_upload(self, f: dict) -> None:
        if self.stop_event.is_set():
            return
        try:
            self._upload_file(f)
            with self._lock:
                f["status"] = "done"
                self.files_done += 1
        except Cancelled:
            return
        except Exception as e:  # noqa: BLE001
            if self.stop_event.is_set():
                return
            with self._lock:
                f["status"] = "error"
                f["error"] = str(e)
                self.files_failed += 1
            self._add_error(f"{f['name']}: {e}")

    def top_level_ids(self) -> list[tuple[str, str]]:
        """(drive_id, tên) của từng mục người dùng kéo lên – dùng để tự lấy link chia sẻ khi xong."""
        out = []
        if not self.plan:
            return out
        for src in self.sources:
            src = os.path.normpath(src)
            name = os.path.basename(src)
            if os.path.isdir(src) or name in self.plan["folder_ids"]:
                fid = self.plan["folder_ids"].get(name)
            else:
                fid = next((f["drive_id"] for f in self.plan["files"]
                            if f["rel_dir"] == "." and f["name"] == name and f.get("drive_id")), None)
            if fid:
                out.append((fid, name))
        return out

    def _children_named(self, parent: str, name: str) -> list[dict]:
        """Liệt kê thư mục đích 1 lần rồi dùng lại (thay vì hỏi Drive cho từng file)."""
        with self._lock:
            cache = self._existing.get(parent)
        if cache is None:
            cache = {}
            for e in self.client.list_children(parent, stop=self.stop_event, order_by=""):
                if e.get("mimeType") != FOLDER_MIME:
                    cache.setdefault(e["name"], []).append(e)
            with self._lock:
                self._existing[parent] = cache
        return cache.get(name, [])

    def _upload_file(self, f: dict) -> None:
        stop = self.stop_event
        parent = self.plan["folder_ids"][f["rel_dir"]]
        path, size = f["local"], f["size"]
        if not os.path.exists(fs(path)):
            raise DriveError("File gốc không còn trên máy")
        if os.path.getsize(fs(path)) != size:
            size = f["size"] = os.path.getsize(fs(path))  # file bị sửa sau khi quét
            f["session"] = ""
        verify = bool(self.settings.get("verify_md5"))
        local_md5 = None
        if not f["session"]:
            existing = [e for e in self._children_named(parent, f["name"]) if int(e.get("size") or -1) == size]
            if existing:
                if verify and existing[0].get("md5Checksum"):
                    local_md5 = md5_file(Path(path), stop)
                    match = [e for e in existing if e.get("md5Checksum") == local_md5]
                else:
                    match = existing
                if match:
                    f["note"] = "đã có trên Drive"
                    f["drive_id"] = match[0]["id"]
                    self._set_progress(f["i"], size)
                    return
        mime = mimetypes.guess_type(f["name"])[0] or "application/octet-stream"
        if size == 0:
            meta = self.client.upload_small(f["name"], parent, b"", mime)
            f["drive_id"] = meta["id"]
            return

        offset, meta = 0, None
        if f["session"]:
            try:
                offset, meta = self.client.upload_status(f["session"], size)
            except DriveError as e:
                if e.status in (404, 410):  # phiên hết hạn (sau ~1 tuần)
                    f["session"] = ""
                else:
                    raise
        if not f["session"]:
            f["session"] = self.client.start_resumable(f["name"], parent, size, mime, _rfc3339(f["mtime"]))
            offset = 0
        self._set_progress(f["i"], offset)
        fails = 0
        limiter = self.manager.ul_limiter
        hasher = hashlib.md5() if (verify and offset == 0 and local_md5 is None) else None
        hashed = 0
        with open(fs(path), "rb") as fh:
            while meta is None:
                if stop.is_set():
                    raise Cancelled()
                fh.seek(offset)
                data = fh.read(UPLOAD_CHUNK)
                if hasher is not None and offset != hashed:
                    hasher = None  # bị lùi/nhảy offset → băm lại cả file ở cuối
                try:
                    start = offset
                    offset, meta = self.client.upload_chunk(
                        f["session"], data, offset, size, stop=stop,
                        on_sent=lambda n: self._add_progress(f["i"], n),
                        throttle=lambda n: limiter.consume(n, stop))
                    if hasher is not None:
                        if offset - start == len(data) or meta is not None:
                            hasher.update(data)
                            hashed = start + len(data)
                        else:
                            hasher.update(data[: max(0, offset - start)])
                            hashed = offset
                    self._set_progress(f["i"], offset)
                    fails = 0
                    self.save_plan()
                except Cancelled:
                    raise
                except Exception as e:  # noqa: BLE001
                    if stop.is_set():
                        raise Cancelled() from e
                    if isinstance(e, DriveError) and e.status in (404, 410):
                        f["session"] = ""
                        raise DriveError("Phiên tải lên hết hạn, bấm Thử lại") from e
                    if not _is_network_error(e):
                        raise
                    fails += 1
                    if fails > 40:
                        raise
                    _sleep(min(30.0, 2 ** min(fails, 5)), stop)
                    try:
                        offset, meta = self.client.upload_status(f["session"], size)
                        self._set_progress(f["i"], offset)
                    except Exception:  # noqa: BLE001
                        pass
        f["drive_id"] = meta.get("id", "")
        f["session"] = ""
        if verify and meta.get("md5Checksum"):
            if local_md5 is None and hasher is not None and hashed == size:
                local_md5 = hasher.hexdigest()
            local_md5 = local_md5 or md5_file(Path(path), stop)
            if meta["md5Checksum"] != local_md5:
                try:
                    self.client.trash(f["drive_id"])
                except Exception:  # noqa: BLE001
                    pass
                raise DriveError("Sai MD5 sau khi tải lên (đã xoá bản lỗi), bấm Thử lại")


# =====================================================================
class TransferManager:
    """Hàng đợi: tối đa 1 job tải xuống + 1 job tải lên chạy cùng lúc."""

    def __init__(self, client: DriveClient, settings: Settings,
                 on_idle: Callable[[], None] | None = None,
                 client_factory: Callable[[str], DriveClient | None] | None = None,
                 current_account: str = "",
                 on_job_done: Callable[[Job], None] | None = None):
        self.client = client
        self.settings = settings
        self.on_idle = on_idle
        self.on_job_done = on_job_done
        self.client_factory = client_factory
        self.current_account = current_account
        self._clients: dict[str, DriveClient] = {}
        if current_account:
            self._clients[current_account] = client
        self.jobs: list[Job] = []
        self._lock = threading.RLock()
        self.dl_limiter = RateLimiter()
        self.ul_limiter = RateLimiter()
        self.auto: AutoBandwidth | None = None
        self._had_work = False
        self._stop = threading.Event()
        self.apply_bandwidth()
        self._load()
        self._sched = threading.Thread(target=self._scheduler, daemon=True, name="scheduler")
        self._sched.start()

    def client_for(self, account: str) -> DriveClient:
        if not account or self.client_factory is None:
            return self.client
        with self._lock:
            c = self._clients.get(account)
        if c is None:
            c = self.client_factory(account)
            if c is None:
                raise RuntimeError(f"Tài khoản {account} đã đăng xuất – đăng nhập lại để tiếp tục")
            with self._lock:
                self._clients[account] = c
        return c

    def set_account(self, account: str, client: DriveClient) -> None:
        """Đổi tài khoản đang xem: job mới dùng tài khoản này, job cũ vẫn chạy bằng tài khoản của nó."""
        with self._lock:
            self._clients[account] = client
        self.client = client
        self.current_account = account

    # ----- băng thông -----
    def apply_bandwidth(self) -> None:
        mode = self.settings.get("bandwidth_mode")
        if self.auto:
            self.auto.stop()
            self.auto = None
        if mode == "limit":
            bps = float(self.settings.get("bandwidth_limit_mbps")) * 1024 * 1024
            self.dl_limiter.set_limit(bps)
            self.ul_limiter.set_limit(bps)
        else:
            self.dl_limiter.set_limit(None)
            self.ul_limiter.set_limit(None)
            if mode == "auto":
                self.auto = AutoBandwidth(self.dl_limiter, self.settings.get("auto_reserve_percent"))
                self.auto.start()

    def total_speed(self) -> tuple[float, float]:
        return self.dl_limiter.meter.rate(), self.ul_limiter.meter.rate()

    # ----- quản lý job -----
    def add_download(self, file_id: str, resource_key: str | None = None, dest_dir: str | None = None,
                     title: str = "") -> DownloadJob:
        dest = dest_dir or self.settings.get("download_dir")
        os.makedirs(fs(dest), exist_ok=True)
        job = DownloadJob(self, file_id, resource_key, dest, title=title)
        with self._lock:
            self.jobs.append(job)
        self.save()
        return job

    def add_upload(self, paths: list[str], parent_id: str, parent_name: str) -> UploadJob:
        job = UploadJob(self, list(paths), parent_id, parent_name)
        with self._lock:
            self.jobs.append(job)
        self.save()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return next((j for j in self.jobs if j.id == job_id), None)

    def pause(self, job: Job) -> None:
        if job.state in (RUNNING, PLANNING):
            job.request_stop(cancel=False)
        elif job.state == QUEUED:
            job.state = PAUSED
            job.message = "Tạm dừng"
        self.save()

    def resume(self, job: Job) -> None:
        if job.state in (PAUSED, ERROR, DONE):
            if job.state == DONE:
                job.retry_failed()
            job.state = QUEUED
            job.message = ""
            self.save()

    def cancel(self, job: Job) -> None:
        if job.state in (RUNNING, PLANNING):
            job.request_stop(cancel=True)
        elif job.state in (QUEUED, PAUSED, ERROR):
            job.cancelled = True
            if job.plan is None and job.plan_path.exists():
                job.load_plan()
            job.on_cancel_cleanup()
            job.state = CANCELLED
            job.message = "Đã huỷ"
        self.save()

    def cancel_all(self) -> None:
        with self._lock:
            jobs = list(self.jobs)
        for j in jobs:
            if j.state in (RUNNING, PLANNING, QUEUED, PAUSED):
                self.cancel(j)

    def remove(self, job: Job) -> None:
        if job.state in (RUNNING, PLANNING):
            return
        if job.state != DONE:
            self.cancel(job)
        job.delete_plan()
        with self._lock:
            if job in self.jobs:
                self.jobs.remove(job)
        self.save()

    def clear_finished(self) -> None:
        with self._lock:
            done = [j for j in self.jobs if j.state in (DONE, CANCELLED) and not j.files_failed]
        for j in done:
            self.remove(j)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [j.snapshot() for j in self.jobs]

    def is_busy(self) -> bool:
        with self._lock:
            return any(j.state in (RUNNING, PLANNING, QUEUED) for j in self.jobs)

    # ----- vòng lặp điều phối -----
    def _scheduler(self) -> None:
        last_save = 0.0
        while not self._stop.is_set():
            time.sleep(0.3)
            with self._lock:
                jobs = list(self.jobs)
            running_kinds = {j.kind for j in jobs if j.thread and j.thread.is_alive()}
            for kind in ("download", "upload"):
                if kind in running_kinds:
                    continue
                nxt = next((j for j in jobs if j.kind == kind and j.state == QUEUED), None)
                if nxt:
                    self._had_work = True
                    nxt.state = PLANNING if nxt.plan is None and not nxt.plan_path.exists() else RUNNING
                    nxt.thread = threading.Thread(target=self._run_job, args=(nxt,), daemon=True,
                                                  name=f"job-{nxt.id}")
                    nxt.thread.start()
                    running_kinds.add(kind)
            if self.auto:
                if any(j.kind == "download" and j.state == RUNNING for j in jobs):
                    self.auto.active.set()
                else:
                    self.auto.active.clear()
            busy = any(j.state in (RUNNING, PLANNING, QUEUED) for j in jobs) or \
                any(j.thread and j.thread.is_alive() for j in jobs)
            if self._had_work and not busy:
                self._had_work = False
                self.save()
                if self.on_idle:
                    try:
                        self.on_idle()
                    except Exception:  # noqa: BLE001
                        pass
            if time.monotonic() - last_save > 5:
                last_save = time.monotonic()
                self.save()

    def _run_job(self, job: Job) -> None:
        job.execute()
        self.save()
        if job.state == DONE and self.on_job_done:
            try:
                self.on_job_done(job)
            except Exception:  # noqa: BLE001
                pass

    # ----- lưu / nạp -----
    @property
    def _jobs_file(self) -> Path:
        return app_dir() / "jobs.json"

    def save(self) -> None:
        with self._lock:
            data = [j.to_json() for j in self.jobs]
        try:
            write_json_atomic(self._jobs_file, data)
        except OSError:
            pass

    def _load(self) -> None:
        for d in read_json(self._jobs_file, []) or []:
            try:
                j = DownloadJob.from_json(self, d) if d.get("kind") == "download" else UploadJob.from_json(self, d)
            except (KeyError, TypeError):
                continue
            if j.state in (RUNNING, PLANNING, QUEUED):
                j.state = QUEUED  # tự tải nối tiếp khi mở lại app
                j.message = "Tự tải nối tiếp"
            self.jobs.append(j)

    def shutdown(self) -> None:
        """Gọi khi thoát app: tạm dừng mọi job (giữ tiến độ để lần sau tải tiếp)."""
        self._stop.set()
        with self._lock:
            jobs = list(self.jobs)
        active = [j for j in jobs if j.state in (RUNNING, PLANNING, QUEUED)]
        for j in active:
            if j.state in (RUNNING, PLANNING):
                j.request_stop(cancel=False)
        for j in active:
            if j.thread:
                j.thread.join(timeout=5)
            j.state = QUEUED  # lần sau mở app sẽ tự chạy tiếp
        if self.auto:
            self.auto.stop()
        self.save()
