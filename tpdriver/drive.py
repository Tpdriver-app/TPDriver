"""Lớp gọi Google Drive API v3 (REST) – an toàn đa luồng, tự thử lại khi lỗi mạng."""
from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.parse
from typing import Callable, Iterable

import requests
from requests.adapters import HTTPAdapter

API_BASE = "https://www.googleapis.com/drive/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_APPS_PREFIX = "application/vnd.google-apps."

FILE_FIELDS = (
    "id,name,mimeType,size,md5Checksum,modifiedTime,createdTime,parents,"
    "thumbnailLink,hasThumbnail,iconLink,webViewLink,resourceKey,driveId,"
    "shortcutDetails(targetId,targetMimeType,targetResourceKey),"
    "capabilities(canDownload,canEdit,canShare,canTrash)"
)

# Định dạng xuất cho file Google Docs/Sheets/Slides (không tải trực tiếp được)
EXPORT_OFFICE = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
    "application/vnd.google-apps.jam": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.script": ("application/vnd.google-apps.script+json", ".json"),
}
EXPORT_PDF = {k: ("application/pdf", ".pdf") for k in EXPORT_OFFICE}
EXPORT_PDF["application/vnd.google-apps.script"] = EXPORT_OFFICE["application/vnd.google-apps.script"]
EXPORT_PDF["application/vnd.google-apps.drawing"] = EXPORT_OFFICE["application/vnd.google-apps.drawing"]

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
RETRYABLE_REASONS = {
    "rateLimitExceeded", "userRateLimitExceeded", "backendError",
    "internalError", "sharingRateLimitExceeded", "downloadQuotaExceeded_retry",
}


class DriveError(Exception):
    def __init__(self, message: str, status: int = 0, reason: str = ""):
        super().__init__(message)
        self.status = status
        self.reason = reason


class Cancelled(Exception):
    """Người dùng bấm Huỷ / Tạm dừng."""


def _error_reason(resp: requests.Response) -> tuple[str, str]:
    try:
        err = resp.json().get("error", {})
        errs = err.get("errors") or [{}]
        return errs[0].get("reason", "") or err.get("status", ""), err.get("message", "")
    except ValueError:
        return "", resp.text[:200]


def parse_drive_link(text: str) -> tuple[str, str | None]:
    """Lấy (file_id, resource_key) từ link Google Drive hoặc ID trần."""
    text = text.strip()
    rk = None
    m = re.search(r"[?&]resourcekey=([\w-]+)", text, re.I)
    if m:
        rk = m.group(1)
    for pat in (r"/folders/([\w-]{10,})", r"/file/d/([\w-]{10,})", r"/d/([\w-]{10,})",
                r"[?&]id=([\w-]{10,})"):
        m = re.search(pat, text)
        if m:
            return m.group(1), rk
    if re.fullmatch(r"[\w-]{10,}", text):
        return text, rk
    raise ValueError("Không nhận ra link/ID Google Drive.")


class DriveClient:
    def __init__(self, creds, api_base: str = API_BASE, upload_base: str = UPLOAD_BASE,
                 max_retries: int = 8):
        self.creds = creds
        self.api = api_base.rstrip("/")
        self.upload_api = upload_base.rstrip("/")
        self.max_retries = max_retries
        self._local = threading.local()
        self._rk_lock = threading.Lock()
        self.resource_keys: dict[str, str] = {}

    # ---------- HTTP ----------
    def session(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            ad = HTTPAdapter(pool_connections=8, pool_maxsize=32, max_retries=0)
            s.mount("https://", ad)
            s.mount("http://", ad)
            self._local.s = s
        return s

    def add_resource_key(self, file_id: str, key: str | None) -> None:
        if key:
            with self._rk_lock:
                self.resource_keys[file_id] = key

    def _headers(self, extra: dict | None) -> dict:
        h = {"Authorization": f"Bearer {self.creds.access_token}"}
        with self._rk_lock:
            if self.resource_keys:
                h["X-Goog-Drive-Resource-Keys"] = ",".join(
                    f"{k}/{v}" for k, v in list(self.resource_keys.items())[-50:])
        if extra:
            h.update(extra)
        return h

    def request(self, method: str, url: str, *, params: dict | None = None, headers: dict | None = None,
                json_body=None, data=None, stream: bool = False, timeout=(20, 90),
                ok: Iterable[int] = (200, 201, 204, 206), stop: threading.Event | None = None,
                retries: int | None = None) -> requests.Response:
        retries = self.max_retries if retries is None else retries
        ok = set(ok)
        attempt = 0
        refreshed = False
        while True:
            if stop is not None and stop.is_set():
                raise Cancelled()
            try:
                resp = self.session().request(
                    method, url, params=params, headers=self._headers(headers), json=json_body,
                    data=data, stream=stream, timeout=timeout)
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as e:
                if attempt >= retries:
                    raise DriveError(f"Lỗi mạng: {e}") from e
                self._sleep_backoff(attempt, stop)
                attempt += 1
                continue
            if resp.status_code in ok:
                return resp
            reason, msg = _error_reason(resp)
            resp.close()
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self.creds.force_refresh()
                continue
            retryable = resp.status_code in RETRYABLE_STATUS or (
                resp.status_code == 403 and reason in RETRYABLE_REASONS)
            if retryable and attempt < retries:
                ra = resp.headers.get("Retry-After")
                self._sleep_backoff(attempt, stop, float(ra) if ra and ra.isdigit() else None)
                attempt += 1
                continue
            raise DriveError(f"HTTP {resp.status_code} {reason}: {msg}", resp.status_code, reason)

    @staticmethod
    def _sleep_backoff(attempt: int, stop: threading.Event | None, fixed: float | None = None) -> None:
        delay = fixed if fixed is not None else min(60.0, (2 ** attempt)) * (0.5 + random.random() / 2)
        end = time.monotonic() + delay
        while time.monotonic() < end:
            if stop is not None and stop.is_set():
                raise Cancelled()
            time.sleep(max(0.0, min(0.2, end - time.monotonic())))

    # ---------- Metadata ----------
    def get(self, file_id: str, fields: str = FILE_FIELDS) -> dict:
        r = self.request("GET", f"{self.api}/files/{file_id}",
                         params={"fields": fields, "supportsAllDrives": "true"})
        return r.json()

    def about(self) -> dict:
        r = self.request("GET", f"{self.api}/about",
                         params={"fields": "user(displayName,emailAddress),storageQuota"})
        return r.json()

    def list_files(self, q: str, page_cb: Callable[[list], None] | None = None,
                   order_by: str = "folder,name_natural", stop: threading.Event | None = None,
                   corpora: str | None = None, drive_id: str | None = None) -> list[dict]:
        out: list[dict] = []
        token = None
        while True:
            params = {
                "q": q, "fields": f"nextPageToken,files({FILE_FIELDS})", "pageSize": 1000,
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }
            if order_by:
                params["orderBy"] = order_by
            if corpora:
                params["corpora"] = corpora
            if drive_id:
                params["driveId"] = drive_id
            if token:
                params["pageToken"] = token
            j = self.request("GET", f"{self.api}/files", params=params, stop=stop).json()
            files = j.get("files", [])
            for f in files:
                self.add_resource_key(f["id"], f.get("resourceKey"))
            out.extend(files)
            if page_cb:
                page_cb(files)
            token = j.get("nextPageToken")
            if not token:
                return out

    def list_children(self, folder_id: str, stop: threading.Event | None = None, **kw) -> list[dict]:
        fid = folder_id.replace("'", "\\'")
        return self.list_files(f"'{fid}' in parents and trashed = false", stop=stop, **kw)

    def list_shared_with_me(self, **kw) -> list[dict]:
        return self.list_files("sharedWithMe = true and trashed = false", **kw)

    def list_shared_drives(self) -> list[dict]:
        out, token = [], None
        while True:
            params = {"pageSize": 100, "fields": "nextPageToken,drives(id,name)"}
            if token:
                params["pageToken"] = token
            j = self.request("GET", f"{self.api}/drives", params=params).json()
            out.extend(j.get("drives", []))
            token = j.get("nextPageToken")
            if not token:
                return out

    def search(self, text: str, **kw) -> list[dict]:
        t = text.replace("\\", "\\\\").replace("'", "\\'")
        return self.list_files(f"name contains '{t}' and trashed = false", order_by="", **kw)

    # ---------- Tải xuống ----------
    def media_response(self, file_id: str, start: int | None = None, end: int | None = None,
                       stop: threading.Event | None = None) -> requests.Response:
        headers = {}
        if start is not None:
            headers["Range"] = f"bytes={start}-{'' if end is None else end}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        try:
            return self.request("GET", f"{self.api}/files/{file_id}", params=params, headers=headers,
                                stream=True, stop=stop, retries=2, timeout=(20, 60))
        except DriveError as e:
            if e.reason == "cannotDownloadAbusiveFile":  # file bị Google gắn cờ – vẫn cho tải
                params["acknowledgeAbuse"] = "true"
                return self.request("GET", f"{self.api}/files/{file_id}", params=params, headers=headers,
                                    stream=True, stop=stop, retries=2, timeout=(20, 60))
            raise

    def export_response(self, file_id: str, mime: str, stop: threading.Event | None = None) -> requests.Response:
        try:
            return self.request("GET", f"{self.api}/files/{file_id}/export", params={"mimeType": mime},
                                stream=True, stop=stop, retries=3, timeout=(20, 180))
        except DriveError as e:
            if e.reason != "exportSizeLimitExceeded":
                raise
        # File quá lớn để export qua API → dùng exportLinks
        links = self.get(file_id, "exportLinks").get("exportLinks", {})
        if mime not in links:
            raise DriveError("File Google quá lớn để xuất ở định dạng này.")
        return self.request("GET", links[mime], stream=True, stop=stop, retries=3, timeout=(20, 300))

    def thumbnail_bytes(self, link: str, size: int = 220) -> bytes:
        link = re.sub(r"=s\d+$", f"=s{size}", link)
        r = self.request("GET", link, retries=1, timeout=(10, 30))
        return r.content

    # ---------- Thao tác ----------
    def create_folder(self, name: str, parent_id: str) -> dict:
        r = self.request("POST", f"{self.api}/files",
                         params={"supportsAllDrives": "true", "fields": FILE_FIELDS},
                         json_body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]})
        return r.json()

    def find_child(self, name: str, parent_id: str, folder: bool | None = None) -> list[dict]:
        n = name.replace("\\", "\\\\").replace("'", "\\'")
        p = parent_id.replace("'", "\\'")
        q = f"name = '{n}' and '{p}' in parents and trashed = false"
        if folder is True:
            q += f" and mimeType = '{FOLDER_MIME}'"
        elif folder is False:
            q += f" and mimeType != '{FOLDER_MIME}'"
        return self.list_files(q, order_by="createdTime")

    def rename(self, file_id: str, new_name: str) -> dict:
        return self.request("PATCH", f"{self.api}/files/{file_id}",
                            params={"supportsAllDrives": "true", "fields": FILE_FIELDS},
                            json_body={"name": new_name}).json()

    def trash(self, file_id: str) -> None:
        self.request("PATCH", f"{self.api}/files/{file_id}", params={"supportsAllDrives": "true"},
                     json_body={"trashed": True})

    def untrash(self, file_id: str) -> None:
        self.request("PATCH", f"{self.api}/files/{file_id}", params={"supportsAllDrives": "true"},
                     json_body={"trashed": False})

    def share_link(self, file_id: str) -> str:
        """Bật 'Bất kỳ ai có link đều xem được' và trả về link."""
        try:
            self.request("POST", f"{self.api}/files/{file_id}/permissions",
                         params={"supportsAllDrives": "true"},
                         json_body={"role": "reader", "type": "anyone"})
        except DriveError as e:
            if e.status not in (403,):  # không có quyền chia sẻ → vẫn trả link hiện có
                raise
        return self.get(file_id, "webViewLink").get("webViewLink", "")

    # ---------- Tải lên ----------
    def start_resumable(self, name: str, parent_id: str, size: int, mime: str = "application/octet-stream",
                        modified_time: str | None = None) -> str:
        meta = {"name": name, "parents": [parent_id]}
        if modified_time:
            meta["modifiedTime"] = modified_time
        r = self.request(
            "POST", f"{self.upload_api}/files",
            params={"uploadType": "resumable", "supportsAllDrives": "true"},
            headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size),
                     "Content-Type": "application/json; charset=UTF-8"},
            data=json.dumps(meta).encode("utf-8"))
        loc = r.headers.get("Location")
        if not loc:
            raise DriveError("Không tạo được phiên tải lên.")
        return loc

    def upload_status(self, session_url: str, size: int) -> tuple[int, dict | None]:
        """Hỏi server đã nhận bao nhiêu byte. Trả (offset, file_meta_nếu_xong)."""
        r = self.request("PUT", session_url, headers={"Content-Range": f"bytes */{size}", "Content-Length": "0"},
                         ok=(200, 201, 308), retries=4)
        if r.status_code in (200, 201):
            return size, r.json()
        rng = r.headers.get("Range")
        if not rng:
            return 0, None
        return int(rng.split("-")[1]) + 1, None

    def upload_chunk(self, session_url: str, data: bytes, start: int, total: int,
                     stop: threading.Event | None = None,
                     on_sent: Callable[[int], None] | None = None,
                     throttle: Callable[[int], None] | None = None) -> tuple[int, dict | None]:
        end = start + len(data) - 1
        body = _StopReader(data, stop, on_sent, throttle)
        r = self.request("PUT", session_url, data=body,
                         headers={"Content-Range": f"bytes {start}-{end}/{total}",
                                  "Content-Length": str(len(data))},
                         params={"fields": "id,name,size,md5Checksum"} if end + 1 == total else None,
                         ok=(200, 201, 308), retries=0, stop=stop, timeout=(20, 300))
        if r.status_code in (200, 201):
            return total, r.json()
        rng = r.headers.get("Range")
        return (int(rng.split("-")[1]) + 1 if rng else 0), None

    def upload_small(self, name: str, parent_id: str, data: bytes, mime: str = "application/octet-stream") -> dict:
        boundary = "tpdriver" + str(random.randint(10 ** 8, 10 ** 9))
        meta = json.dumps({"name": name, "parents": [parent_id]})
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode("utf-8") + data + \
               f"\r\n--{boundary}--".encode()
        r = self.request("POST", f"{self.upload_api}/files",
                         params={"uploadType": "multipart", "supportsAllDrives": "true",
                                 "fields": "id,name,size,md5Checksum"},
                         headers={"Content-Type": f"multipart/related; boundary={boundary}"}, data=body)
        return r.json()


class _StopReader:
    """Gửi 1 khúc dữ liệu từng phần 256 KB: dừng NGAY khi bấm Tạm dừng/Huỷ, cập nhật tiến độ mượt
    và giới hạn băng thông đều đặn (thay vì gửi cả khúc 32 MB một lèo)."""

    def __init__(self, data: bytes, stop, on_sent=None, throttle=None):
        self._mv = memoryview(data)
        self._pos = 0
        self._stop = stop
        self._on_sent = on_sent
        self._throttle = throttle

    def __len__(self) -> int:
        return len(self._mv)

    def read(self, n: int = -1) -> bytes:
        if self._stop is not None and self._stop.is_set():
            raise Cancelled()
        n = 256 * 1024 if n is None or n < 0 else min(n, 256 * 1024)
        out = self._mv[self._pos:self._pos + n].tobytes()
        self._pos += len(out)
        if out:
            if self._throttle:
                self._throttle(len(out))
            if self._on_sent:
                self._on_sent(len(out))
        return out


def is_folder(f: dict) -> bool:
    return f.get("mimeType") == FOLDER_MIME


def human_size(n: float | None) -> str:
    if n is None:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def quote(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def scan_summary(client: "DriveClient", file_id: str, resource_key: str | None = None,
                 stop: threading.Event | None = None,
                 progress: Callable[[int, int], None] | None = None) -> dict:
    """Quét nhanh 1 link: tên, là thư mục hay file, tổng số file & dung lượng (để xem trước khi tải)."""
    client.add_resource_key(file_id, resource_key)
    meta = client.get(file_id)
    if meta.get("mimeType") == SHORTCUT_MIME:
        sd = meta.get("shortcutDetails") or {}
        client.add_resource_key(sd.get("targetId"), sd.get("targetResourceKey"))
        meta = client.get(sd["targetId"])
    out = {"id": meta["id"], "name": meta["name"], "is_folder": meta.get("mimeType") == FOLDER_MIME,
           "files": 0, "folders": 0, "bytes": 0, "google_docs": 0}
    if not out["is_folder"]:
        out["files"] = 1
        out["bytes"] = int(meta.get("size") or 0)
        return out
    queue, seen = [meta["id"]], {meta["id"]}
    while queue:
        if stop is not None and stop.is_set():
            raise Cancelled()
        for c in client.list_children(queue.pop(0), stop=stop, order_by=""):
            mime = c.get("mimeType", "")
            if mime == SHORTCUT_MIME:
                sd = c.get("shortcutDetails") or {}
                if sd.get("targetMimeType") == FOLDER_MIME and sd.get("targetId") not in seen:
                    seen.add(sd["targetId"])
                    queue.append(sd["targetId"])
                    out["folders"] += 1
                elif sd.get("targetMimeType") != FOLDER_MIME:
                    out["files"] += 1
            elif mime == FOLDER_MIME:
                if c["id"] not in seen:
                    seen.add(c["id"])
                    queue.append(c["id"])
                    out["folders"] += 1
            else:
                out["files"] += 1
                if mime.startswith(GOOGLE_APPS_PREFIX):
                    out["google_docs"] += 1
                out["bytes"] += int(c.get("size") or 0)
        if progress:
            progress(out["files"], out["bytes"])
    return out


def find_drive_links(text: str) -> list[str]:
    """Tìm mọi link Google Drive trong 1 đoạn văn bản (tin nhắn Zalo, email...)."""
    return re.findall(r"https?://(?:drive|docs)\.google\.com/[^\s<>\"')]+", text or "")
