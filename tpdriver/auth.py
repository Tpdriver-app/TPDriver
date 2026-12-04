"""Đăng nhập Google (OAuth 2.0 cho ứng dụng desktop, PKCE + loopback).

Chỉ dùng thư viện `requests`, không cần google-auth.
Chủ app tạo OAuth Client ID loại "Desktop app" 1 lần rồi đặt client_secret.json vào assets/ trước khi
build → người dùng cài xong chỉ việc bấm "Đăng nhập bằng Google". (Vẫn hỗ trợ tự chọn file nếu bản build
không gắn sẵn.)
"""
from __future__ import annotations

import base64
import hashlib
import html
import secrets
import shutil
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

from .config import app_dir, read_json, write_json_atomic

SCOPES = ["https://www.googleapis.com/auth/drive"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"


class AuthError(Exception):
    pass


def client_secret_path() -> Path:
    return app_dir() / "client_secret.json"


def bundled_secret_path() -> Path:
    """client_secret.json gắn sẵn trong bản build (assets/) → người dùng không phải tạo."""
    import sys
    base = getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent.parent
    return Path(base) / "assets" / "client_secret.json"


def has_client_secret() -> bool:
    return client_secret_path().exists() or bundled_secret_path().exists()


def token_path() -> Path:
    return app_dir() / "token.json"


def install_client_secret(src: str | Path) -> None:
    """Kiểm tra & chép file client_secret.json người dùng chọn vào thư mục app."""
    data = read_json(Path(src))
    if not isinstance(data, dict):
        raise AuthError("File không phải JSON hợp lệ.")
    info = data.get("installed") or data.get("web")
    if not info or "client_id" not in info:
        raise AuthError("File không phải client_secret của Google (thiếu client_id).")
    if "installed" not in data:
        raise AuthError('Client ID phải là loại "Desktop app" (Ứng dụng máy tính).')
    shutil.copyfile(src, client_secret_path())


def load_client() -> dict:
    data = read_json(client_secret_path()) or read_json(bundled_secret_path())
    if not data or "installed" not in data:
        raise AuthError("Chưa có file client_secret.json.")
    return data["installed"]


class Credentials:
    """Giữ access token, tự làm mới bằng refresh token (an toàn đa luồng)."""

    def __init__(self, token: dict, client: dict, save_path: Path | None = None):
        self._token = dict(token)
        self._client = client
        self._save_path = save_path
        self._lock = threading.Lock()

    @property
    def access_token(self) -> str:
        with self._lock:
            if time.time() > self._token.get("expires_at", 0) - 120:
                self._refresh_locked()
            return self._token["access_token"]

    def force_refresh(self) -> None:
        with self._lock:
            self._refresh_locked()

    def _refresh_locked(self) -> None:
        rt = self._token.get("refresh_token")
        if not rt:
            raise AuthError("Phiên đăng nhập hết hạn, hãy đăng nhập lại.")
        last_err = None
        for attempt in range(5):
            try:
                r = requests.post(
                    self._client.get("token_uri", TOKEN_URI),
                    data={
                        "client_id": self._client["client_id"],
                        "client_secret": self._client.get("client_secret", ""),
                        "refresh_token": rt,
                        "grant_type": "refresh_token",
                    },
                    timeout=30,
                )
            except requests.RequestException as e:  # rớt mạng: thử lại
                last_err = e
                time.sleep(min(2 ** attempt, 20))
                continue
            if r.status_code == 200:
                j = r.json()
                self._token["access_token"] = j["access_token"]
                self._token["expires_at"] = time.time() + int(j.get("expires_in", 3600))
                if j.get("refresh_token"):
                    self._token["refresh_token"] = j["refresh_token"]
                if self._save_path:
                    write_json_atomic(self._save_path, self._token)
                return
            if r.status_code in (400, 401):
                raise AuthError("Phiên đăng nhập đã bị thu hồi hoặc hết hạn, hãy đăng nhập lại.")
            last_err = AuthError(f"Lỗi làm mới token: HTTP {r.status_code}")
            time.sleep(min(2 ** attempt, 20))
        raise AuthError(f"Không làm mới được token: {last_err}")


def accounts_dir() -> Path:
    d = app_dir() / "accounts"
    d.mkdir(exist_ok=True)
    return d


def _account_file(email: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "@._-" else "_" for c in email.lower())
    return accounts_dir() / f"{safe}.json"


def list_accounts() -> list[str]:
    """Email các tài khoản đã đăng nhập trên máy này."""
    _migrate_old_token()
    out = []
    for p in sorted(accounts_dir().glob("*.json")):
        tok = read_json(p)
        if tok and tok.get("refresh_token") and tok.get("email"):
            out.append(tok["email"])
    return out


def load_account(email: str) -> Credentials | None:
    tok = read_json(_account_file(email))
    if not tok or "refresh_token" not in tok:
        return None
    try:
        client = load_client()
    except AuthError:
        return None
    return Credentials(tok, client, _account_file(email))


def save_account(creds: Credentials) -> str:
    """Hỏi Google email của tài khoản vừa đăng nhập rồi lưu token theo email đó."""
    r = requests.get("https://www.googleapis.com/drive/v3/about", params={"fields": "user(emailAddress)"},
                     headers={"Authorization": f"Bearer {creds.access_token}"}, timeout=30)
    if r.status_code != 200:
        raise AuthError(f"Không đọc được thông tin tài khoản (HTTP {r.status_code}).")
    email = r.json()["user"]["emailAddress"]
    with creds._lock:
        creds._token["email"] = email
        creds._save_path = _account_file(email)
        write_json_atomic(creds._save_path, creds._token)
    return email


def remove_account(email: str) -> None:
    """Đăng xuất 1 tài khoản: thu hồi quyền & xoá token trên máy."""
    p = _account_file(email)
    tok = read_json(p)
    if tok and tok.get("refresh_token"):
        try:
            requests.post(REVOKE_URI, params={"token": tok["refresh_token"]}, timeout=10)
        except requests.RequestException:
            pass
    try:
        p.unlink()
    except OSError:
        pass


def _migrate_old_token() -> None:
    old = token_path()
    tok = read_json(old)
    if not tok or not tok.get("refresh_token"):
        return
    try:
        creds = Credentials(tok, load_client(), None)
        save_account(creds)
        old.unlink()
    except Exception:  # noqa: BLE001 – không có mạng: thử lại lần sau
        pass


_SUCCESS_PAGE = """<!doctype html><meta charset="utf-8"><title>TP Driver</title>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h2>{msg}</h2><p>Bạn có thể đóng tab này và quay lại TP Driver.</p></body>"""


def login_interactive(cancel_event: threading.Event | None = None, timeout: int = 300) -> Credentials:
    """Mở trình duyệt để đăng nhập Google, chờ mã trả về qua 127.0.0.1."""
    client = load_client()
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" not in q and "error" not in q:
                self.send_response(404)
                self.end_headers()
                return
            if q.get("state", [""])[0] != state:
                result["error"] = "state không khớp"
            elif "error" in q:
                result["error"] = q["error"][0]
            else:
                result["code"] = q["code"][0]
            msg = "Đăng nhập thành công ✅" if "code" in result else "Đăng nhập thất bại ❌"
            body = _SUCCESS_PAGE.format(msg=html.escape(msg)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.5
    redirect_uri = f"http://127.0.0.1:{server.server_port}/"
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = client.get("auth_uri", AUTH_URI) + "?" + urllib.parse.urlencode(params)
    webbrowser.open(url)
    deadline = time.time() + timeout
    try:
        while not result and time.time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthError("Đã huỷ đăng nhập.")
            server.handle_request()
    finally:
        server.server_close()
    if "code" not in result:
        raise AuthError("Đăng nhập không thành công: " + result.get("error", "hết thời gian chờ"))

    r = requests.post(
        client.get("token_uri", TOKEN_URI),
        data={
            "code": result["code"],
            "client_id": client["client_id"],
            "client_secret": client.get("client_secret", ""),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=30,
    )
    if r.status_code != 200:
        raise AuthError(f"Đổi mã đăng nhập thất bại: {r.text[:300]}")
    j = r.json()
    if "refresh_token" not in j:
        raise AuthError("Google không trả refresh_token. Hãy gỡ quyền app trong tài khoản Google rồi thử lại.")
    tok = {
        "access_token": j["access_token"],
        "refresh_token": j["refresh_token"],
        "expires_at": time.time() + int(j.get("expires_in", 3600)),
    }
    return Credentials(tok, client, None)  # gọi save_account() để lưu theo email


class StaticCredentials:
    """Dùng cho kiểm thử: token cố định."""

    def __init__(self, token: str = "test"):
        self._t = token

    @property
    def access_token(self) -> str:
        return self._t

    def force_refresh(self) -> None:
        pass


__all__ = [
    "AuthError", "Credentials", "StaticCredentials", "install_client_secret", "has_client_secret",
    "list_accounts", "load_account", "save_account", "remove_account", "login_interactive", "client_secret_path",
]
