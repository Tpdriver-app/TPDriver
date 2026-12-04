"""Hộp thoại: thiết lập lần đầu / đăng nhập, cài đặt, đếm ngược tắt máy."""
from __future__ import annotations

import os
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from .. import auth
from ..drive import human_size
from .workers import run_async

SETUP_TEXT = """<h2>Chào mừng đến TP Driver 👋</h2>
<p>Bản app này chưa gắn sẵn chìa khoá Google. Cần 1 file <b>client_secret.json</b> (làm 1 lần, ~10 phút):</p>
<ol>
<li>Vào <a href="https://console.cloud.google.com/">console.cloud.google.com</a> → tạo Project mới.</li>
<li><i>APIs &amp; Services → Library</i> → bật <b>Google Drive API</b>.</li>
<li><i>Google Auth Platform → Audience</i> → <b>External</b> → bấm <b>Publish app</b>.</li>
<li><i>Clients → Create client</i> → loại <b>Desktop app</b> → tải file JSON.</li>
<li>Bấm nút bên dưới và chọn file JSON vừa tải.</li>
</ol>
<p style="color:gray">Muốn người khác cài xong chỉ việc đăng nhập: đặt file này vào thư mục <b>assets/</b> rồi đóng gói lại (xem README).</p>"""


class LoginDialog(QDialog):
    """Bước 1: chọn client_secret.json (nếu chưa có). Bước 2: đăng nhập Google qua trình duyệt."""

    def __init__(self, parent=None, adding: bool = False):
        super().__init__(parent)
        self.setWindowTitle("TP Driver – Thêm tài khoản Google" if adding else "TP Driver – Đăng nhập")
        self.setMinimumWidth(560)
        self.creds = None
        self.email = ""
        self._cancel = threading.Event()

        self.info = QLabel(SETUP_TEXT)
        self.info.setWordWrap(True)
        self.info.setOpenExternalLinks(True)
        self.info.setTextFormat(Qt.TextFormat.RichText)
        self.btn_secret = QPushButton("📄 Chọn file client_secret.json…")
        self.btn_secret.clicked.connect(self.pick_secret)
        self.btn_login = QPushButton("🔐 Đăng nhập bằng Google")
        self.btn_login.setDefault(True)
        self.btn_login.clicked.connect(self.login)
        self.status = QLabel()
        self.status.setWordWrap(True)

        lay = QVBoxLayout(self)
        lay.addWidget(self.info)
        row = QHBoxLayout()
        row.addWidget(self.btn_secret)
        row.addWidget(self.btn_login)
        lay.addLayout(row)
        lay.addWidget(self.status)
        self._update()

    def _update(self):
        has = auth.has_client_secret()
        self.btn_login.setEnabled(has)
        if has:
            self.info.setText("<h2>TP Driver</h2><p>Bấm <b>Đăng nhập bằng Google</b>. Trình duyệt sẽ mở ra, "
                              "chọn tài khoản Google và bấm <b>Cho phép</b> để TP Driver truy cập Google Drive.</p>"
                              "<p style='color:gray'>Nếu Google báo “Google chưa xác minh ứng dụng này”: bấm "
                              "<i>Nâng cao → Đi tới TP Driver</i>. App chỉ chạy trên máy bạn, không gửi dữ liệu "
                              "đi đâu khác ngoài Google.</p>")
            # bản build có gắn sẵn chìa khoá → ẩn hẳn bước chọn file cho người dùng
            self.btn_secret.setVisible(not auth.bundled_secret_path().exists())
            self.btn_secret.setText("Đổi file client_secret.json…")

    def pick_secret(self):
        path, _ = QFileDialog.getOpenFileName(self, "Chọn client_secret.json", "", "JSON (*.json)")
        if not path:
            return
        try:
            auth.install_client_secret(path)
        except auth.AuthError as e:
            QMessageBox.warning(self, "File không hợp lệ", str(e))
            return
        self._update()

    def login(self):
        self.btn_login.setEnabled(False)
        self.btn_secret.setEnabled(False)
        self.status.setText("⏳ Đang chờ bạn đăng nhập trên trình duyệt…")
        self._cancel.clear()

        def ok(res):
            self.creds, self.email = res
            self.accept()

        def fail(msg):
            self.status.setText("❌ " + msg)
            self.btn_login.setEnabled(True)
            self.btn_secret.setEnabled(True)

        def job():
            creds = auth.login_interactive(self._cancel)
            return creds, auth.save_account(creds)

        run_async(job, ok, fail)

    def reject(self):
        self._cancel.set()
        super().reject()


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Cài đặt")
        self.setMinimumWidth(520)
        f = QFormLayout()

        self.dl_dir = QLineEdit(settings.get("download_dir"))
        browse = QPushButton("…")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.dl_dir)
        row.addWidget(browse)
        f.addRow("Thư mục tải về mặc định:", row)

        self.parallel = QSpinBox()
        self.parallel.setRange(1, 16)
        self.parallel.setValue(int(settings.get("parallel_files")))
        f.addRow("Số file tải song song:", self.parallel)

        self.segments = QSpinBox()
        self.segments.setRange(1, 16)
        self.segments.setValue(int(settings.get("segments_per_file")))
        f.addRow("Số luồng cho 1 file lớn:", self.segments)

        self.seg_min = QSpinBox()
        self.seg_min.setRange(4, 1024)
        self.seg_min.setSuffix(" MB")
        self.seg_min.setValue(int(settings.get("segment_min_size_mb")))
        f.addRow("Chia luồng khi file lớn hơn:", self.seg_min)

        self.bw_mode = QComboBox()
        self.bw_mode.addItem("Tự động – chừa băng thông cho app khác", "auto")
        self.bw_mode.addItem("Giới hạn cố định", "limit")
        self.bw_mode.addItem("Không giới hạn", "unlimited")
        self.bw_mode.setCurrentIndex(max(0, self.bw_mode.findData(settings.get("bandwidth_mode"))))
        f.addRow("Băng thông:", self.bw_mode)

        self.reserve = QSpinBox()
        self.reserve.setRange(5, 70)
        self.reserve.setSuffix(" %")
        self.reserve.setValue(int(settings.get("auto_reserve_percent")))
        f.addRow("Chừa lại cho app khác (Tự động):", self.reserve)

        self.limit = QDoubleSpinBox()
        self.limit.setRange(0.1, 10000)
        self.limit.setSuffix(" MB/s")
        self.limit.setValue(float(settings.get("bandwidth_limit_mbps")))
        f.addRow("Giới hạn (Cố định):", self.limit)

        from .theme import MODES
        self.theme = QComboBox()
        for key, label in MODES:
            self.theme.addItem(label, key)
        self.theme.setCurrentIndex(max(0, self.theme.findData(settings.get("theme"))))
        f.addRow("Giao diện:", self.theme)

        self.md5 = QCheckBox("Kiểm tra MD5 sau khi tải (khuyên dùng)")
        self.md5.setChecked(bool(settings.get("verify_md5")))
        f.addRow("", self.md5)

        self.export = QComboBox()
        self.export.addItem("Word / Excel / PowerPoint", "office")
        self.export.addItem("PDF", "pdf")
        self.export.setCurrentIndex(max(0, self.export.findData(settings.get("google_export_format"))))
        f.addRow("Google Docs/Sheets/Slides tải về dạng:", self.export)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(f)
        lay.addWidget(QLabel("<small>Thay đổi số luồng áp dụng cho lượt tải kế tiếp.</small>"))
        lay.addWidget(bb)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Thư mục tải về", self.dl_dir.text())
        if d:
            self.dl_dir.setText(d)

    def _save(self):
        self.settings.update({
            "download_dir": self.dl_dir.text().strip(),
            "parallel_files": self.parallel.value(),
            "segments_per_file": self.segments.value(),
            "segment_min_size_mb": self.seg_min.value(),
            "bandwidth_mode": self.bw_mode.currentData(),
            "auto_reserve_percent": self.reserve.value(),
            "bandwidth_limit_mbps": self.limit.value(),
            "verify_md5": self.md5.isChecked(),
            "google_export_format": self.export.currentData(),
            "theme": self.theme.currentData(),
        })
        self.accept()


class ShutdownCountdown(QDialog):
    """Đếm ngược 60 giây trước khi tắt máy – có nút Huỷ."""

    def __init__(self, seconds: int = 60, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Tải xong – sắp tắt máy")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.left = seconds
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        btn = QPushButton("Huỷ tắt máy")
        btn.clicked.connect(self.reject)
        now = QPushButton("Tắt ngay")
        now.clicked.connect(self.accept)
        lay = QVBoxLayout(self)
        lay.addWidget(self.label)
        row = QHBoxLayout()
        row.addWidget(btn)
        row.addWidget(now)
        lay.addLayout(row)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self._render()

    def _render(self):
        self.label.setText(f"<h3>✅ Đã tải xong tất cả</h3>Máy sẽ tắt sau <b>{self.left}</b> giây…")

    def _tick(self):
        self.left -= 1
        if self.left <= 0:
            self.timer.stop()
            self.accept()
        else:
            self._render()


class LinkDownloadDialog(QDialog):
    """Dán 1 hoặc nhiều link Drive → kiểm tra (tên, số file, dung lượng) → chọn nơi lưu → tải về máy."""

    def __init__(self, client, settings, dest_dir: str, text: str = "", parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QPlainTextEdit, QTableWidget, QTableWidgetItem
        self._QTableWidgetItem = QTableWidgetItem
        self.client = client
        self.settings = settings
        self.setWindowTitle("Tải từ link Google Drive về máy")
        self.setMinimumSize(760, 560)
        self.results: dict[int, dict] = {}   # dòng → kết quả quét
        self._links: list[tuple[str, str | None]] = []
        self._stop = threading.Event()
        self._gen = 0

        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("Dán 1 hoặc nhiều link, mỗi link 1 dòng\n"
                                     "https://drive.google.com/drive/folders/…")
        self.edit.setPlainText(text)
        self.edit.setFixedHeight(110)
        b_paste = QPushButton("📋 Dán từ clipboard")
        b_paste.clicked.connect(self._paste)
        b_scan = QPushButton("🔍 Kiểm tra link")
        b_scan.clicked.connect(self.scan)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Tên", "Số file", "Dung lượng", "Trạng thái"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 3):
            h.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)

        # Lưu vào: gõ/dán đường dẫn, chọn thư mục, hoặc chọn nhanh thư mục dùng gần đây
        self.dest_box = QComboBox()
        self.dest_box.setEditable(True)
        self.dest_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        recent = [d for d in (settings.get("recent_dirs") or []) if d != dest_dir and os.path.isdir(d)]
        self.dest_box.addItem(dest_dir)
        for d in recent[:6]:
            self.dest_box.addItem(d)
        self.dest_box.setToolTip("Chọn nhanh thư mục đã dùng gần đây")
        self.dest = self.dest_box.lineEdit()
        b_dest = QPushButton("Đổi thư mục…")
        b_dest.clicked.connect(self._pick_dest)
        self.dest.textChanged.connect(self._update_summary)
        self.summary = QLabel()
        self.btn_start = QPushButton("⬇ Bắt đầu tải về máy")
        self.btn_start.setDefault(True)
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self._start)
        b_cancel = QPushButton("Huỷ")
        b_cancel.clicked.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Dán link thư mục, link file hoặc Drive dùng chung (nhiều link: mỗi link 1 dòng). "
                             "Dán cả đoạn tin nhắn cũng được – app tự lọc ra link."))
        lay.addWidget(self.edit)
        r1 = QHBoxLayout()
        r1.addWidget(b_paste)
        r1.addWidget(b_scan)
        r1.addStretch(1)
        lay.addLayout(r1)
        lay.addWidget(self.table, 1)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("Lưu vào:"))
        r2.addWidget(self.dest_box, 1)
        r2.addWidget(b_dest)
        lay.addLayout(r2)
        keep = QLabel("✅ Giữ nguyên cấu trúc thư mục, không nén ZIP · kiểm tra đủ file & MD5")
        lay.addWidget(keep)
        r3 = QHBoxLayout()
        r3.addWidget(self.summary, 1)
        r3.addWidget(b_cancel)
        r3.addWidget(self.btn_start)
        lay.addLayout(r3)
        if text.strip():
            self.scan()

    # ----------
    def _paste(self):
        from PySide6.QtWidgets import QApplication
        t = QApplication.clipboard().text().strip()
        if t:
            cur = self.edit.toPlainText().strip()
            self.edit.setPlainText((cur + "\n" if cur else "") + t)
            self.scan()

    def _pick_dest(self):
        d = QFileDialog.getExistingDirectory(self, "Lưu vào thư mục", self.dest.text())
        if d:
            self.dest.setText(d)

    def _set(self, row, col, text, color=None):
        it = self._QTableWidgetItem(text)
        if color:
            from PySide6.QtGui import QColor
            it.setForeground(QColor(color))
        self.table.setItem(row, col, it)

    def scan(self):
        from ..drive import find_drive_links, parse_drive_link
        self._stop.set()                 # dừng lượt quét cũ
        self._stop = threading.Event()
        self._gen += 1
        gen, stop = self._gen, self._stop
        raw = self.edit.toPlainText()
        tokens = find_drive_links(raw) or raw.split()
        self._links, self.results = [], {}
        self.table.setRowCount(0)
        seen = set()
        for tok in tokens:
            try:
                fid, rk = parse_drive_link(tok)
            except ValueError:
                row = self.table.rowCount()
                self.table.insertRow(row)
                self._set(row, 0, tok[:80])
                self._set(row, 3, "Không phải link Drive – bỏ qua", "#d9534f")
                self._links.append(("", None))
                continue
            if fid in seen:
                continue
            seen.add(fid)
            row = self.table.rowCount()
            self.table.insertRow(row)
            self._links.append((fid, rk))
            self._set(row, 0, tok[:80])
            self._set(row, 3, "⏳ Đang quét…")

            def job(fid=fid, rk=rk):
                from ..drive import scan_summary
                return scan_summary(self.client, fid, rk, stop)

            def ok(res, row=row):
                if gen != self._gen:
                    return
                self.results[row] = res
                self._set(row, 0, ("📁 " if res["is_folder"] else "📄 ") + res["name"])
                self._set(row, 1, f"{res['files']:,}".replace(",", "."))
                self._set(row, 2, human_size(res["bytes"]))
                self._set(row, 3, "✅ Sẵn sàng", "#2e9e5b")
                self._update_summary()

            def fail(msg, row=row):
                if gen != self._gen:
                    return
                if "404" in msg or "notFound" in msg:
                    msg = "Không có quyền xem – nhờ chủ thư mục chia sẻ cho email của bạn"
                self._set(row, 3, "❌ " + msg[:120], "#d9534f")
                self._update_summary()

            run_async(job, ok, fail)
        self._update_summary()

    def _update_summary(self):
        import shutil
        n = len(self.results)
        files = sum(r["files"] for r in self.results.values())
        size = sum(r["bytes"] for r in self.results.values())
        free = ""
        try:
            d = self.dest.text()
            while d and not os.path.isdir(d):
                d = os.path.dirname(d)
            if d:
                f = shutil.disk_usage(d).free
                free = f" – ổ đĩa còn trống {human_size(f)}"
                if size > f:
                    free += "  ⚠ KHÔNG ĐỦ CHỖ"
        except OSError:
            pass
        self.summary.setText(f"{n} link · {files:,} file · {human_size(size)}{free}".replace(",", "."))
        self.btn_start.setEnabled(n > 0)

    def chosen(self) -> list[tuple[str, str | None, str]]:
        """(file_id, resource_key, tên) của các link quét thành công."""
        out = []
        for row, res in sorted(self.results.items()):
            fid, rk = self._links[row]
            out.append((fid, rk, res["name"]))
        return out

    def dest_path(self) -> str:
        return self.dest.text().strip()

    def _start(self):
        d = self.dest_path()
        if d:
            recent = [x for x in (self.settings.get("recent_dirs") or []) if x != d]
            self.settings.set("recent_dirs", [d] + recent[:7])
        self._stop.set()
        self.accept()

    def reject(self):
        self._stop.set()
        super().reject()
