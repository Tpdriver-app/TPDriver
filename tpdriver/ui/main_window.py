"""Cửa sổ chính TP Driver: Máy tính | Google Drive + hàng đợi truyền tải."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu,
                               QMessageBox, QPushButton, QSplitter, QSystemTrayIcon, QToolBar, QToolButton,
                               QVBoxLayout, QWidget)

from .. import auth, system
from ..config import APP_NAME, APP_VERSION, Settings
from ..drive import SHORTCUT_MIME, DriveClient, find_drive_links, human_size
from ..transfers import TransferManager
from .dialogs import LinkDownloadDialog, LoginDialog, SettingsDialog, ShutdownCountdown
from .drive_pane import DrivePane
from .local_pane import LocalPane
from .theme import apply_theme, resolve
from .transfers_panel import TransfersPanel
from .workers import run_async


def _client_for_account(email: str) -> DriveClient | None:
    creds = auth.load_account(email)
    return DriveClient(creds) if creds else None


class MainWindow(QMainWindow):
    idle = Signal()
    job_done = Signal(object)   # từ thread engine → thread giao diện

    def __init__(self, creds, email: str):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.resize(1360, 860)
        self.settings = Settings()
        self.email = email
        self.settings.set("current_account", email)
        self.client = DriveClient(creds)
        self.manager = TransferManager(self.client, self.settings, on_idle=self.idle.emit,
                                       client_factory=_client_for_account, current_account=email,
                                       on_job_done=self.job_done.emit)
        self.idle.connect(self._on_idle)
        self.job_done.connect(self._on_job_done)

        # ----- thanh trên: dán link | sáng/tối | cài đặt | tài khoản -----
        tb = QToolBar("Chính")
        tb.setMovable(False)
        self.addToolBar(tb)
        self.link_edit = QLineEdit()
        self.link_edit.setPlaceholderText("Dán link Google Drive rồi bấm Enter để tải về máy…")
        self.link_edit.setClearButtonEnabled(True)
        self.link_edit.returnPressed.connect(self.download_from_link)
        go = QPushButton("⬇ Tải về máy")
        go.clicked.connect(self.download_from_link)
        box = QWidget()
        hl = QHBoxLayout(box)
        hl.setContentsMargins(4, 2, 4, 2)
        logo = QLabel()
        logo.setPixmap(QApplication.windowIcon().pixmap(28, 28))
        hl.addWidget(logo)
        hl.addWidget(QLabel("<b>TP DRIVER</b>"))
        hl.addSpacing(12)
        hl.addWidget(self.link_edit, 1)
        hl.addWidget(go)
        tb.addWidget(box)
        self.act_theme = QAction(self)
        self.act_theme.triggered.connect(self.toggle_theme)
        tb.addAction(self.act_theme)
        self._update_theme_action()
        act_settings = QAction("⚙", self)
        act_settings.setToolTip("Cài đặt")
        act_settings.triggered.connect(self.open_settings)
        tb.addAction(act_settings)
        self.acct_btn = QToolButton()
        self.acct_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.acct_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.acct_menu = QMenu(self)
        self.acct_btn.setMenu(self.acct_menu)
        tb.addWidget(self.acct_btn)

        # ----- 2 khung + hàng đợi -----
        view_mode = self.settings.get("view_mode")
        self.local = LocalPane(self.settings.get("download_dir"), view_mode)
        self.drive = DrivePane(self.client, self.settings)
        self.drive.set_view(view_mode)
        self.transfers = TransfersPanel(self.manager, self.settings)

        self.split_top = QSplitter(Qt.Orientation.Horizontal)
        self.split_top.addWidget(self.local)
        self.split_top.addWidget(self.drive)
        self.split_top.setStretchFactor(0, 2)
        self.split_top.setStretchFactor(1, 3)
        self.split_main = QSplitter(Qt.Orientation.Vertical)
        self.split_main.addWidget(self.split_top)
        self.split_main.addWidget(self.transfers)
        self.split_main.setStretchFactor(0, 3)
        self.split_main.setStretchFactor(1, 1)
        self.split_main.setSizes([560, 260])
        # nhớ kích thước 2 khung đã kéo chỉnh
        for sp, key in ((self.split_top, "split_top"), (self.split_main, "split_main")):
            sizes = self.settings.get(key)
            if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(x, int) and x > 50 for x in sizes):
                sp.setSizes(sizes)

        # ----- thanh báo: phát hiện link Drive trong clipboard -----
        self.clip_bar = QFrame()
        self.clip_bar.setStyleSheet("QFrame{background:palette(alternate-base);border-bottom:1px solid palette(highlight)}")
        cb = QHBoxLayout(self.clip_bar)
        cb.setContentsMargins(12, 6, 12, 6)
        self.clip_label = QLabel()
        b_yes = QPushButton("⬇ Tải về máy")
        b_yes.clicked.connect(self._use_clip)
        b_no = QPushButton("Bỏ qua")
        b_no.clicked.connect(self.clip_bar.hide)
        cb.addWidget(self.clip_label, 1)
        cb.addWidget(b_yes)
        cb.addWidget(b_no)
        self.clip_bar.hide()
        self._clip_seen = ""
        self._clip_text = ""

        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self.clip_bar)
        v.addWidget(self.split_main)
        self.setCentralWidget(central)

        # ----- thanh trạng thái: nút Hoàn tác xoá -----
        self.undo_btn = QPushButton("↶ Hoàn tác")
        self.undo_btn.clicked.connect(self._undo_trash)
        self.undo_btn.hide()
        self.statusBar().addPermanentWidget(self.undo_btn)
        self._last_trashed: list = []
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.timeout.connect(self.undo_btn.hide)

        # ----- thông báo hệ thống (Windows / macOS) khi tải xong -----
        self.tray = QSystemTrayIcon(QApplication.windowIcon(), self)
        self.tray.setToolTip(APP_NAME)
        self.tray.messageClicked.connect(self._on_notice_clicked)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self._notice_target: tuple[str, str] | None = None

        # ----- nối tín hiệu -----
        self.drive.download_requested.connect(lambda items: self.download_items(items, self.local.current_dir()))
        self.drive.upload_requested.connect(self.upload_paths)
        self.drive.trashed.connect(self._on_trashed)
        self.local.download_requested.connect(self.download_items)
        self.local.upload_requested.connect(lambda paths: self.drive.upload_paths(paths))
        self.local.view_toggle_requested.connect(self.toggle_view)
        self.drive.view_toggle_requested.connect(self.toggle_view)
        self.transfers.copy_link_requested.connect(self._copy_job_link)
        for w in (self.drive, self.local):
            w.status.connect(self.toast)

        paste_link = QAction(self)
        paste_link.setShortcut(QKeySequence("Ctrl+Shift+V"))
        paste_link.triggered.connect(self._paste_link)
        self.addAction(paste_link)

        self.statusBar().showMessage("Sẵn sàng")
        self._rebuild_account_menu()
        self._load_quota()
        QApplication.instance().applicationStateChanged.connect(self._on_app_state)
        self._check_clipboard()

    # ---------- chung ----------
    def toast(self, msg: str):
        self.statusBar().showMessage(msg, 8000)

    def toggle_view(self):
        mode = "list" if self.settings.get("view_mode") != "list" else "grid"
        self.settings.set("view_mode", mode)
        self.local.set_view(mode)
        self.drive.set_view(mode)

    # ---------- tài khoản ----------
    def _rebuild_account_menu(self, quota: str = ""):
        # thanh trên gọn: chỉ hiện email, dung lượng Drive xem khi rê chuột / trong menu
        self.acct_btn.setText(f"👤 {self.email} ▾")
        self.acct_btn.setToolTip(f"{self.email}{quota}".replace("  ·  ", " · "))
        m = self.acct_menu
        m.clear()
        title = m.addAction("Tài khoản Google Drive" + (f" ({quota.strip(' ·')})" if quota else ""))
        title.setEnabled(False)
        for em in auth.list_accounts():
            a = m.addAction(("✓  " if em == self.email else "     ") + em)
            a.triggered.connect(lambda _=False, em=em: self.switch_account(em))
        m.addSeparator()
        m.addAction("＋  Thêm tài khoản Google", self.add_account)
        m.addAction("⎋  Đăng xuất tài khoản đang chọn", self.logout)

    def _load_quota(self):
        client = self.client

        def ok(info):
            if client is not self.client:
                return
            q = info.get("storageQuota", {})
            used, limit = int(q.get("usage", 0)), int(q.get("limit", 0) or 0)
            quota = f"  ·  {human_size(used)} / {human_size(limit)}" if limit else f"  ·  {human_size(used)}"
            self._rebuild_account_menu(quota)
        run_async(client.about, ok, lambda _m: None)

    def switch_account(self, email: str):
        if email == self.email:
            return
        creds = auth.load_account(email)
        if creds is None:
            QMessageBox.warning(self, APP_NAME, f"Tài khoản {email} cần đăng nhập lại.")
            return
        self.email = email
        self.settings.set("current_account", email)
        self.client = DriveClient(creds)
        self.manager.set_account(email, self.client)
        self.drive.set_client(self.client)
        self._rebuild_account_menu()
        self._load_quota()
        self.toast(f"Đang xem Drive của {email} – các lượt tải đang chạy vẫn tiếp tục bình thường")

    def add_account(self):
        dlg = LoginDialog(self, adding=True)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.email:
            self.switch_account(dlg.email)
            self._rebuild_account_menu()

    def logout(self):
        if QMessageBox.question(self, "Đăng xuất", f"Đăng xuất {self.email} khỏi TP Driver trên máy này?") \
                != QMessageBox.StandardButton.Yes:
            return
        gone = self.email
        for j in list(self.manager.jobs):
            if j.account == gone:
                self.manager.cancel(j)
        auth.remove_account(gone)
        others = auth.list_accounts()
        if others:
            self.email = ""
            self.switch_account(others[0])
            self.toast(f"Đã đăng xuất {gone}")
        else:
            self.settings.set("current_account", "")
            QMessageBox.information(self, APP_NAME, "Đã đăng xuất. Mở lại app để đăng nhập.")
            self.close()

    # ---------- tải từ link ----------
    def _paste_link(self):
        self.open_link_dialog(QApplication.clipboard().text().strip())

    def download_from_link(self):
        text = self.link_edit.text().strip()
        self.link_edit.clear()
        self.open_link_dialog(text)

    def open_link_dialog(self, text: str = ""):
        self.clip_bar.hide()
        dlg = LinkDownloadDialog(self.client, self.settings, self.local.current_dir(), text, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        dest = dlg.dest_path() or self.local.current_dir()
        items = dlg.chosen()
        for fid, rk, name in items:
            self.manager.add_download(fid, rk, dest, title=name)
        self.toast(f"✅ Đã thêm {len(items)} link vào hàng đợi → {dest}")

    def _on_app_state(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self._check_clipboard()

    def _check_clipboard(self):
        """Khi quay lại app mà clipboard có link Drive mới → hiện thanh gợi ý tải về."""
        text = QApplication.clipboard().text() or ""
        links = find_drive_links(text)
        if not links or text == self._clip_seen:
            return
        self._clip_seen = text
        self._clip_text = "\n".join(links)
        first = links[0] if len(links[0]) <= 70 else links[0][:70] + "…"
        more = f" (+{len(links) - 1} link)" if len(links) > 1 else ""
        self.clip_label.setText(f"📋 Phát hiện link Google Drive trong clipboard: {first}{more}")
        self.clip_bar.show()

    def _use_clip(self):
        self.open_link_dialog(self._clip_text)

    def download_items(self, items: list, dest: str):
        for it in items:
            fid, rk = it["id"], it.get("resourceKey")
            if it.get("mimeType") == SHORTCUT_MIME and it.get("shortcutDetails"):
                fid = it["shortcutDetails"]["targetId"]
                rk = it["shortcutDetails"].get("targetResourceKey")
            self.manager.add_download(fid, rk, dest, title=it.get("name", ""))
        self.toast(f"✅ Đã thêm {len(items)} mục vào hàng đợi tải về → {dest}")

    def upload_paths(self, paths: list, parent_id: str, parent_name: str):
        self.manager.add_upload(paths, parent_id, parent_name)
        self.toast(f"✅ Đang chép {len(paths)} mục lên “{parent_name}” – xong sẽ tự copy link gửi khách")

    # ---------- xoá + hoàn tác ----------
    def _on_trashed(self, items: list):
        self._last_trashed = items
        self.toast(f"🗑 Đã chuyển {len(items)} mục vào thùng rác Drive")
        self.undo_btn.show()
        self._undo_timer.start(20000)

    def _undo_trash(self):
        items, client = self._last_trashed, self.client
        self.undo_btn.hide()

        def job():
            for fid, _name in items:
                client.untrash(fid)

        def ok(_r):
            self.toast(f"↶ Đã khôi phục {len(items)} mục")
            self.drive.refresh()

        run_async(job, ok, lambda m: QMessageBox.warning(self, "Không hoàn tác được", m))

    # ---------- xong việc: thông báo + tự copy link ----------
    def _notify(self, title: str, text: str, target: tuple[str, str] | None):
        self._notice_target = target
        if self.tray.isVisible():
            self.tray.showMessage(title, text, QApplication.windowIcon(), 10000)
        QApplication.beep()
        QApplication.alert(self)
        self.toast(f"{title}: {text.splitlines()[0]}")

    def _on_notice_clicked(self):
        t = self._notice_target
        if not t:
            return
        if t[0] == "open":
            system.open_path(t[1])
        elif t[0] == "copy":
            QApplication.clipboard().setText(t[1])
            self.toast("🔗 Đã copy lại link gửi khách")
        self.showNormal()
        self.activateWindow()

    def _on_job_done(self, job):
        size = human_size(job.total_bytes)
        if job.kind == "download":
            extra = f" · {job.files_failed} file lỗi" if job.files_failed else " · đủ file, MD5 khớp"
            self._notify("Tải về xong", f"{job.title}\n{job.files_total} file · {size}{extra}",
                         ("open", job.location()))
            return
        self._share_upload(job, notify=True)

    def _copy_job_link(self, job_id: str):
        job = self.manager.get(job_id)
        if job:
            self._share_upload(job, notify=False)

    def _share_upload(self, job, notify: bool):
        """Bật chia sẻ 'ai có link đều xem' cho mục vừa tải lên rồi copy link để dán gửi khách."""
        tops = job.top_level_ids()
        client = self.manager.client_for(job.account)
        if not tops:
            return

        def work():
            return [f"{name}: {client.share_link(fid)}" if len(tops) > 1 else client.share_link(fid)
                    for fid, name in tops]

        def ok(links):
            text = "\n".join(links)
            QApplication.clipboard().setText(text)
            self._clip_seen = QApplication.clipboard().text()  # không tự hỏi tải lại link của chính mình
            if notify:
                self._notify("Tải lên Drive xong – đã copy link", f"{job.title}\nDán gửi khách luôn (Ctrl+V)",
                             ("copy", text))
            else:
                self.toast("🔗 Đã copy link gửi khách")

        run_async(work, ok, lambda m: self.toast("⚠ Tải lên xong nhưng chưa lấy được link: " + m[:80]))

    # ---------- giao diện sáng / tối ----------
    def _update_theme_action(self):
        dark = resolve(QApplication.instance(), self.settings.get("theme")) == "dark"
        self.act_theme.setText("☀️" if dark else "🌙")
        self.act_theme.setToolTip("Chuyển sang giao diện sáng" if dark else "Chuyển sang giao diện tối")

    def toggle_theme(self):
        app = QApplication.instance()
        new = "light" if resolve(app, self.settings.get("theme")) == "dark" else "dark"
        self.settings.set("theme", new)
        apply_theme(app, new)
        self._update_theme_action()

    def open_settings(self):
        if SettingsDialog(self.settings, self).exec() == QDialog.DialogCode.Accepted:
            self.manager.apply_bandwidth()
            apply_theme(QApplication.instance(), self.settings.get("theme"))
            self._update_theme_action()

    # ---------- hết việc ----------
    def _on_idle(self):
        self.drive.refresh()
        if not self.settings.get("shutdown_when_done"):
            return
        dlg = ShutdownCountdown(60, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._save_layout()
            self.manager.shutdown()
            system.shutdown_computer()
            QApplication.quit()
        else:
            self.transfers.chk_shutdown.setChecked(False)

    def _save_layout(self):
        self.settings.update({"split_top": self.split_top.sizes(), "split_main": self.split_main.sizes()})

    def closeEvent(self, e):  # noqa: N802
        if self.manager.is_busy():
            r = QMessageBox.question(
                self, "Đang tải", "Vẫn còn mục đang tải. Thoát bây giờ?\n"
                "Tiến độ được lưu lại – lần sau mở app sẽ tự tải nối tiếp.")
            if r != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
        self._save_layout()
        self.manager.shutdown()
        self.tray.hide()
        e.accept()
