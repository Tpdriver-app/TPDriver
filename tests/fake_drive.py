"""Server Google Drive giả lập (chạy local) để kiểm thử engine, có thể giả lập rớt mạng."""
from __future__ import annotations

import hashlib
import json
import random
import re
import threading
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FOLDER = "application/vnd.google-apps.folder"


class FakeDrive:
    def __init__(self):
        self.files: dict[str, dict] = {}
        self.data: dict[str, bytes] = {}
        self.sessions: dict[str, dict] = {}
        self.flaky = 0.0          # xác suất cắt kết nối giữa chừng
        self.corrupt_once: set[str] = set()
        self.slow = 0.0           # giây ngủ mỗi 64KB
        self.range_requests = 0
        self.latency = 0.0        # giây trễ mỗi request (giả lập VN ↔ Google)
        self.conn_bps = 0         # giới hạn tốc độ mỗi kết nối (byte/s), 0 = không giới hạn
        self.requests = 0
        self.partial_puts = 0     # số lần server chỉ nhận 1 nửa khúc (giả lập rớt giữa chừng)
        self.lock = threading.Lock()
        self._t = 0
        self.add("root", "My Drive", FOLDER, None)

    def add(self, fid, name, mime, parent, data: bytes | None = None, extra=None):
        self._t += 1
        f = {"id": fid, "name": name, "mimeType": mime, "parents": [parent] if parent else [],
             "createdTime": f"2024-01-01T00:00:{self._t:02d}.000Z", "modifiedTime": "2024-05-01T10:00:00.000Z"}
        if data is not None:
            self.data[fid] = data
            f["size"] = str(len(data))
            f["md5Checksum"] = hashlib.md5(data).hexdigest()
        if extra:
            f.update(extra)
        self.files[fid] = f
        return f

    def start(self):
        drive = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj, code=200, headers=None):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):  # noqa: N802
                drive.requests += 1
                import time as _t
                _t.sleep(drive.latency)
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                m = re.fullmatch(r"/drive/v3/files/([^/]+)/export", u.path)
                if m:
                    b = f"EXPORT {m.group(1)} {q['mimeType']}".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                m = re.fullmatch(r"/drive/v3/files/([^/]+)", u.path)
                if m:
                    fid = m.group(1)
                    if fid not in drive.files:
                        return self._json({"error": {"errors": [{"reason": "notFound"}], "message": "nf"}}, 404)
                    if q.get("alt") == "media":
                        return self._media(fid)
                    return self._json(drive.files[fid])
                if u.path == "/drive/v3/files":
                    query = q.get("q", "")
                    res = list(drive.files.values())
                    pm = re.search(r"'([^']+)' in parents", query)
                    if pm:
                        res = [f for f in res if pm.group(1) in f["parents"]]
                    nm = re.search(r"name = '((?:[^'\\]|\\.)*)'", query)
                    if nm:
                        name = nm.group(1).replace("\\'", "'").replace("\\\\", "\\")
                        res = [f for f in res if f["name"] == name]
                    if f"mimeType = '{FOLDER}'" in query:
                        res = [f for f in res if f["mimeType"] == FOLDER]
                    if f"mimeType != '{FOLDER}'" in query:
                        res = [f for f in res if f["mimeType"] != FOLDER]
                    res = [f for f in res if not f.get("trashed")]
                    # phân trang 3 mục/trang để thử nextPageToken
                    start = int(q.get("pageToken", 0))
                    page = res[start:start + 3]
                    out = {"files": page}
                    if start + 3 < len(res):
                        out["nextPageToken"] = str(start + 3)
                    return self._json(out)
                self._json({"error": {"message": "?"}}, 404)

            def _media(self, fid):
                data = drive.data[fid]
                if fid in drive.corrupt_once:
                    drive.corrupt_once.discard(fid)
                    data = bytes([data[0] ^ 0xFF]) + data[1:]
                rng = self.headers.get("Range")
                start, end = 0, len(data) - 1
                code = 200
                if rng:
                    drive.range_requests += 1
                    a, b = rng.split("=")[1].split("-")
                    start = int(a)
                    end = int(b) if b else len(data) - 1
                    code = 206
                body = data[start:end + 1]
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                import time
                pos = 0
                while pos < len(body):
                    chunk = body[pos:pos + 65536]
                    if drive.flaky and random.random() < drive.flaky and pos > 0:
                        self.wfile.write(chunk[: len(chunk) // 2])
                        self.wfile.flush()
                        self.close_connection = True
                        try:
                            self.connection.shutdown(2)
                        except OSError:
                            pass
                        return
                    try:
                        self.wfile.write(chunk)
                    except OSError:
                        return
                    pos += len(chunk)
                    if drive.conn_bps:
                        time.sleep(len(chunk) / drive.conn_bps)
                    if drive.slow:
                        time.sleep(drive.slow)

            def do_POST(self):  # noqa: N802
                drive.requests += 1
                import time as _t
                _t.sleep(drive.latency)
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                body = self._body()
                if u.path == "/drive/v3/files":
                    meta = json.loads(body)
                    fid = uuid.uuid4().hex[:10]
                    f = drive.add(fid, meta["name"], meta["mimeType"], meta["parents"][0])
                    return self._json(f)
                if u.path == "/upload/drive/v3/files" and q.get("uploadType") == "resumable":
                    meta = json.loads(body)
                    sid = uuid.uuid4().hex
                    drive.sessions[sid] = {"meta": meta, "size": int(self.headers["X-Upload-Content-Length"]),
                                           "buf": bytearray()}
                    host = self.headers["Host"]
                    return self._json({}, 200, {"Location": f"http://{host}/upload/session/{sid}"})
                if u.path == "/upload/drive/v3/files" and q.get("uploadType") == "multipart":
                    ctype = self.headers["Content-Type"]
                    boundary = ctype.split("boundary=")[1]
                    parts = body.split(f"--{boundary}".encode())
                    meta = json.loads(parts[1].split(b"\r\n\r\n", 1)[1].strip())
                    data = parts[2].split(b"\r\n\r\n", 1)[1][:-2]
                    f = drive.add(uuid.uuid4().hex[:10], meta["name"], "application/octet-stream",
                                  meta["parents"][0], data)
                    return self._json(f)
                m = re.fullmatch(r"/drive/v3/files/([^/]+)/permissions", u.path)
                if m:
                    drive.files[m.group(1)]["shared"] = True
                    return self._json({"id": "anyone"})
                self._json({"error": {"message": "?"}}, 404)

            def do_PATCH(self):  # noqa: N802
                u = urllib.parse.urlparse(self.path)
                m = re.fullmatch(r"/drive/v3/files/([^/]+)", u.path)
                drive.files[m.group(1)].update(json.loads(self._body()))
                self._json(drive.files[m.group(1)])

            def do_PUT(self):  # noqa: N802
                drive.requests += 1
                import time as _t
                _t.sleep(drive.latency)
                u = urllib.parse.urlparse(self.path)
                sid = u.path.rsplit("/", 1)[1]
                s = drive.sessions.get(sid)
                n = int(self.headers.get("Content-Length") or 0)
                parts = []
                while n > 0:   # đọc từ từ như mạng thật (TCP tự nghẽn phía gửi)
                    b = self.rfile.read(min(65536, n))
                    if not b:
                        break
                    parts.append(b)
                    n -= len(b)
                    if drive.conn_bps:
                        _t.sleep(len(b) / drive.conn_bps)
                body = b"".join(parts)
                if n > 0:
                    return  # client huỷ giữa chừng
                if s is None:
                    return self._json({"error": {"message": "gone"}}, 404)
                cr = self.headers["Content-Range"]
                if cr.startswith("bytes */"):
                    pass
                else:
                    a = int(cr.split(" ")[1].split("-")[0])
                    if a == len(s["buf"]):
                        if drive.partial_puts > 0 and len(body) > 1:
                            drive.partial_puts -= 1
                            body = body[: len(body) // 3]
                        s["buf"] += body
                if len(s["buf"]) >= s["size"]:
                    if "file" not in s:
                        s["file"] = drive.add(uuid.uuid4().hex[:10], s["meta"]["name"], "application/octet-stream",
                                              s["meta"]["parents"][0], bytes(s["buf"]))
                    return self._json(s["file"], 200)
                hdr = {"Range": f"bytes=0-{len(s['buf']) - 1}"} if s["buf"] else {}
                self.send_response(308)
                for k, v in hdr.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        port = self.server.server_port
        return f"http://127.0.0.1:{port}/drive/v3", f"http://127.0.0.1:{port}/upload/drive/v3"
