"""Khung phải: duyệt Google Drive như Explorer (lưới thumbnail / chi tiết)."""
from __future__ import annotations

import datetime as _dt
import json
import webbrowser

from PySide6.QtCore import QAbstractTableModel, QItemSelectionModel, QMimeData, QModelIndex, QSize, Qt, Signal
from PySide6.QtGui import QAction, QIcon, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QStyle,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ..drive import FOLDER_MIME, SHORTCUT_MIME, human_size
from .workers import ThumbLoader, run_async

DRIVE_MIME = "application/x-tpdriver-items"
SHARED_WITH_ME = "__shared__"


def _fmt_time(s: str | None) -> str:
    if not s:
        return ""
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return s


def is_folder_item(it: dict) -> bool:
    return it.get("mimeType") == FOLDER_MIME or (
        it.get("mimeType") == SHORTCUT_MIME
        and (it.get("shortcutDetails") or {}).get("targetMimeType") == FOLDER_MIME)


def drive_items_from_mime(md: QMimeData) -> list[dict]:
    if md is None or not md.hasFormat(DRIVE_MIME):
        return []
    try:
        return json.loads(bytes(md.data(DRIVE_MIME)).decode("utf-8"))
    except ValueError:
        return []


class DriveModel(QAbstractTableModel):
    COLS = ["Tên", "Kích thước", "Ngày sửa"]

    def __init__(self, thumbs: ThumbLoader, style: QStyle):
        super().__init__()
        self.items: list[dict] = []
        self._row: dict[str, int] = {}
        self.thumbs = thumbs
        self._thumb_icons: dict[str, QIcon] = {}
        self.folder_icon = style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.file_icon = style.standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        self.link_icon = style.standardIcon(QStyle.StandardPixmap.SP_FileLinkIcon)
        thumbs.loaded.connect(self._on_thumb)

    def set_items(self, items: list[dict]) -> None:
        self.beginResetModel()
        self.items = items
        self._row = {it["id"]: i for i, it in enumerate(items)}
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.COLS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.COLS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        it = self.items[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return it["name"]
            if col == 1:
                return "" if is_folder_item(it) else human_size(int(it["size"])) if it.get("size") else ""
            if col == 2:
                return _fmt_time(it.get("modifiedTime"))
        elif role == Qt.ItemDataRole.DecorationRole and col == 0:
            if is_folder_item(it):
                return self.folder_icon
            icon = self._thumb_icons.get(it["id"])
            if icon is not None:
                return icon
            if it.get("hasThumbnail") and it.get("thumbnailLink"):
                self.thumbs.request(it["id"], it["thumbnailLink"], it.get("modifiedTime", ""))
            return self.link_icon if it.get("mimeType") == SHORTCUT_MIME else self.file_icon
        elif role == Qt.ItemDataRole.ToolTipRole:
            parts = [it["name"]]
            if it.get("size"):
                parts.append(human_size(int(it["size"])))
            if it.get("modifiedTime"):
                parts.append("Sửa: " + _fmt_time(it["modifiedTime"]))
            return "\n".join(parts)
        elif role == Qt.ItemDataRole.TextAlignmentRole and col == 1:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        elif role == Qt.ItemDataRole.UserRole:
            return it
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        f = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        if is_folder_item(self.items[index.row()]):
            f |= Qt.ItemFlag.ItemIsDropEnabled
        return f

    def mimeTypes(self):  # noqa: N802
        return [DRIVE_MIME]

    def supportedDragActions(self):  # noqa: N802
        return Qt.DropAction.CopyAction

    def mimeData(self, indexes):  # noqa: N802
        rows = sorted({i.row() for i in indexes})
        return make_drive_mime([self.items[r] for r in rows])

    def _on_thumb(self, fid: str, img) -> None:
        self._thumb_icons[fid] = QIcon(QPixmap.fromImage(img))
        r = self._row.get(fid)
        if r is not None:
            idx = self.index(r, 0)
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])


def make_drive_mime(items: list[dict]) -> QMimeData:
    md = QMimeData()
    slim = [{"id": it["id"], "name": it["name"], "mimeType": it.get("mimeType"),
             "resourceKey": it.get("resourceKey"), "shortcutDetails": it.get("shortcutDetails")} for it in items]
    md.setData(DRIVE_MIME, json.dumps(slim).encode("utf-8"))
    md.setText("\n".join(it["name"] for it in items))
    return md


class _DropMixin:
    """Nhận file thả từ máy tính (Explorer/Finder hoặc khung trái) để tải lên."""
    pane: "DrivePane"

    def _setup_dnd(self):
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

    def dragEnterEvent(self, e):  # noqa: N802
        if e.mimeData().hasUrls():
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
        else:
            e.ignore()

    def dragMoveEvent(self, e):  # noqa: N802
        if e.mimeData().hasUrls():
            e.setDropAction(Qt.DropAction.CopyAction)
            e.accept()
        else:
            e.ignore()

    def dropEvent(self, e):  # noqa: N802
        urls = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if not urls:
            e.ignore()
            return
        idx = self.indexAt(e.position().toPoint())
        target = None
        if idx.isValid():
            it = idx.data(Qt.ItemDataRole.UserRole)
            if it and is_folder_item(it):
                target = it
        e.setDropAction(Qt.DropAction.CopyAction)
        e.accept()
        self.pane.upload_paths(urls, target)


class DriveGrid(_DropMixin, QListView):
    def __init__(self, pane):
        super().__init__()
        self.pane = pane
        self._setup_dnd()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setIconSize(QSize(120, 120))
        self.setGridSize(QSize(146, 170))
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setWordWrap(True)
        self.setUniformItemSizes(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)


class DriveDetails(_DropMixin, QTreeView):
    def __init__(self, pane):
        super().__init__()
        self.pane = pane
        self._setup_dnd()
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setIconSize(QSize(24, 24))
        self.setSortingEnabled(False)


class DrivePane(QWidget):
    """Khung Google Drive."""
    download_requested = Signal(list)      # list[dict] item Drive
    upload_requested = Signal(list, str, str)  # paths, parent_id, parent_name
    trashed = Signal(list)                     # [(id, tên)] vừa chuyển vào thùng rác → cho Hoàn tác
    view_toggle_requested = Signal()
    status = Signal(str)

    def __init__(self, client, settings, parent=None):
        super().__init__(parent)
        self.client = client
        self.settings = settings
        self.thumbs = ThumbLoader(client, self)
        self.model = DriveModel(self.thumbs, self.style())
        self.history: list[tuple[str, str]] = []  # (id, tên) – breadcrumb
        self._load_token = 0

        # --- thanh công cụ ---
        self.location = QComboBox()
        self.location.addItem("🗂  Drive của tôi", "root")
        self.location.activated.connect(self._on_location)

        def btn(text, tip, slot, icon=None):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            if icon is not None:
                b.setIcon(self.style().standardIcon(icon))
                b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            b.clicked.connect(slot)
            return b

        self.btn_up = btn("Lên", "Lên thư mục cha (Backspace)", self.go_up, QStyle.StandardPixmap.SP_ArrowUp)
        self.btn_refresh = btn("Làm mới", "Tải lại danh sách (F5)", self.refresh,
                               QStyle.StandardPixmap.SP_BrowserReload)
        self.btn_newdir = btn("Thư mục mới", "Tạo thư mục", self.new_folder,
                              QStyle.StandardPixmap.SP_FileDialogNewFolder)
        self.btn_upload = btn("Tải lên", "Chọn file để tải lên thư mục này", self._pick_upload,
                              QStyle.StandardPixmap.SP_ArrowUp)
        self.btn_download = btn("Tải về", "Tải mục đã chọn về thư mục đang mở bên trái", self.download_selected,
                                QStyle.StandardPixmap.SP_ArrowDown)
        self.btn_link = btn("🔗 Lấy link", "Bật chia sẻ & copy link", self.copy_share_link)
        self.btn_view = btn("☰", "Đổi kiểu xem lưới / danh sách (cả 2 khung)", self.view_toggle_requested.emit)
        self.btn_trash = btn("Xoá", "Chuyển mục đã chọn vào thùng rác Drive (Delete) – có Hoàn tác",
                             self.trash_selected, QStyle.StandardPixmap.SP_TrashIcon)
        self.search = QLineEdit()
        self.search.setPlaceholderText("🔍 Tìm trên Drive…")
        self.search.setClearButtonEnabled(True)
        self.search.returnPressed.connect(self.do_search)

        top = QHBoxLayout()
        top.addWidget(self.location, 1)
        top.addWidget(self.search, 1)
        bar = QHBoxLayout()
        for b in (self.btn_up, self.btn_refresh, self.btn_newdir, self.btn_upload, self.btn_download,
                  self.btn_link, self.btn_trash):
            bar.addWidget(b)
        bar.addStretch(1)
        bar.addWidget(self.btn_view)
        self.crumb = QLabel()
        self.crumb.setTextFormat(Qt.TextFormat.RichText)
        self.crumb.linkActivated.connect(self._crumb_clicked)

        # --- 2 kiểu xem ---
        self.grid = DriveGrid(self)
        self.details = DriveDetails(self)
        for v in (self.grid, self.details):
            v.setModel(self.model)
            v.doubleClicked.connect(self._open_index)
            v.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            v.customContextMenuRequested.connect(self._context_menu)
        hdr = self.details.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.grid)
        self.stack.addWidget(self.details)
        if self.settings.get("view_mode") == "list":
            self.stack.setCurrentWidget(self.details)

        self.info = QLabel()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        title = QLabel("<b>☁️ Google Drive</b>")
        lay.addWidget(title)
        lay.addLayout(top)
        lay.addLayout(bar)
        lay.addWidget(self.crumb)
        lay.addWidget(self.stack, 1)
        lay.addWidget(self.info)

        # --- phím tắt ---
        def sc(seq, slot):
            a = QAction(self)
            a.setShortcut(QKeySequence(seq))
            a.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            a.triggered.connect(slot)
            self.addAction(a)

        sc(QKeySequence.StandardKey.Copy, self.copy_items)
        sc(QKeySequence.StandardKey.Paste, self.paste)
        sc(QKeySequence.StandardKey.Delete, self.trash_selected)
        sc("Backspace", self.go_up)
        sc("F5", self.refresh)
        sc("F2", self.rename_selected)
        sc("Ctrl+Shift+N", self.new_folder)
        sc("Ctrl+L", self.copy_share_link)

        self._load_shared_drives()
        self.open_folder("root", "Drive của tôi", reset=True)

    # ---------- điều hướng ----------
    @property
    def view(self) -> QAbstractItemView:
        return self.stack.currentWidget()

    def current_folder(self) -> tuple[str, str] | None:
        if not self.history or self.history[-1][0] in (SHARED_WITH_ME, "__search__"):
            return None
        return self.history[-1]

    def _load_shared_drives(self):
        """Drive dùng chung (chỉ tài khoản Workspace mới có) – không có thì ẩn luôn ô chọn."""
        while self.location.count() > 1:
            self.location.removeItem(1)
        self.location.setVisible(False)
        client = self.client

        def ok(drives):
            if client is not self.client:
                return
            for d in drives:
                self.location.addItem("🏢  " + d["name"], d["id"])
            self.location.setVisible(self.location.count() > 1)
        run_async(client.list_shared_drives, ok, lambda _e: None)

    def set_client(self, client) -> None:
        """Đổi sang tài khoản Google khác."""
        self.client = client
        self.thumbs.client = client
        self.model.set_items([])
        self._load_shared_drives()
        self.open_folder("root", "Drive của tôi", reset=True)

    def _on_location(self, i: int):
        fid = self.location.itemData(i)
        name = self.location.itemText(i).split("  ", 1)[-1]
        self.open_folder(fid, name, reset=True)

    def open_folder(self, folder_id: str, name: str, reset: bool = False):
        if reset:
            self.history = []
        self.history.append((folder_id, name))
        self.refresh()

    def go_up(self):
        if len(self.history) > 1:
            self.history.pop()
            self.refresh()

    def _crumb_clicked(self, href: str):
        n = int(href)
        self.history = self.history[: n + 1]
        self.refresh()

    def _update_crumb(self):
        parts = [f'<a href="{i}">{name}</a>' for i, (_fid, name) in enumerate(self.history)]
        self.crumb.setText(" › ".join(parts))
        can_write = self.current_folder() is not None
        self.btn_upload.setEnabled(can_write)
        self.btn_newdir.setEnabled(can_write)
        self.btn_up.setEnabled(len(self.history) > 1)

    def refresh(self):
        if not self.history:
            return
        fid, _name = self.history[-1]
        self._update_crumb()
        self._load_token += 1
        token = self._load_token
        self.info.setText("Đang tải danh sách…")
        self.thumbs.clear_failed()

        if fid == SHARED_WITH_ME:
            fn = self.client.list_shared_with_me
        elif fid == "__search__":
            q = self.search.text().strip()
            fn = lambda: self.client.search(q)  # noqa: E731
        else:
            fn = lambda: self.client.list_children(fid)  # noqa: E731

        def ok(items):
            if token != self._load_token:
                return
            items.sort(key=lambda x: (not is_folder_item(x), x["name"].casefold()))
            self.model.set_items(items)
            n_dir = sum(1 for x in items if is_folder_item(x))
            total = sum(int(x.get("size") or 0) for x in items)
            self.info.setText(f"{n_dir} thư mục, {len(items) - n_dir} file – {human_size(total)}")

        def err(msg):
            if token == self._load_token:
                self.info.setText("❌ " + msg)

        run_async(fn, ok, err)

    def do_search(self):
        q = self.search.text().strip()
        if not q:
            return
        if self.history and self.history[-1][0] == "__search__":
            self.history.pop()
        self.history.append(("__search__", f"Tìm: {q}"))
        self.refresh()

    def set_view(self, mode: str) -> None:
        self.stack.setCurrentWidget(self.details if mode == "list" else self.grid)
        self.btn_view.setText("▦" if mode == "list" else "☰")

    def _open_index(self, idx: QModelIndex):
        it = idx.data(Qt.ItemDataRole.UserRole)
        if not it:
            return
        if is_folder_item(it):
            fid = it["id"]
            if it.get("mimeType") == SHORTCUT_MIME:
                fid = it["shortcutDetails"]["targetId"]
            self.open_folder(fid, it["name"])
        elif it.get("webViewLink"):
            webbrowser.open(it["webViewLink"])

    # ---------- chọn ----------
    def selected_items(self) -> list[dict]:
        sm: QItemSelectionModel = self.view.selectionModel()
        rows = sorted({i.row() for i in sm.selectedIndexes()})
        return [self.model.items[r] for r in rows]

    # ---------- thao tác ----------
    def download_selected(self):
        items = self.selected_items()
        if not items:
            self.status.emit("Hãy chọn file/thư mục cần tải")
            return
        self.download_requested.emit(items)

    def copy_items(self):
        items = self.selected_items()
        if items:
            QApplication.clipboard().setMimeData(make_drive_mime(items))
            self.status.emit(f"Đã copy {len(items)} mục – bấm Ctrl+V ở khung máy tính để tải về")

    def paste(self):
        md = QApplication.clipboard().mimeData()
        if md is not None and md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
            if paths:
                self.upload_paths(paths)
                return
        self.status.emit("Clipboard không có file/thư mục từ máy tính")

    def upload_paths(self, paths: list[str], target: dict | None = None):
        if target is not None:
            fid = target["id"]
            if target.get("mimeType") == SHORTCUT_MIME:
                fid = target["shortcutDetails"]["targetId"]
            folder = (fid, target["name"])
        else:
            folder = self.current_folder()
        if folder is None:
            QMessageBox.information(self, "TP Driver", "Hãy mở một thư mục trên Drive để tải lên.")
            return
        self.upload_requested.emit(paths, folder[0], folder[1])

    def _pick_upload(self):
        from PySide6.QtWidgets import QFileDialog
        files, _ = QFileDialog.getOpenFileNames(self, "Chọn file tải lên")
        if files:
            self.upload_paths(files)

    def new_folder(self):
        folder = self.current_folder()
        if folder is None:
            return
        name, ok = QInputDialog.getText(self, "Thư mục mới", "Tên thư mục:")
        if ok and name.strip():
            run_async(lambda: self.client.create_folder(name.strip(), folder[0]),
                      lambda _r: self.refresh(), lambda m: QMessageBox.warning(self, "Lỗi", m))

    def rename_selected(self):
        items = self.selected_items()
        if len(items) != 1:
            return
        it = items[0]
        name, ok = QInputDialog.getText(self, "Đổi tên", "Tên mới:", text=it["name"])
        if ok and name.strip() and name != it["name"]:
            run_async(lambda: self.client.rename(it["id"], name.strip()),
                      lambda _r: self.refresh(), lambda m: QMessageBox.warning(self, "Lỗi", m))

    def trash_selected(self):
        items = self.selected_items()
        if not items:
            return
        if QMessageBox.question(self, "Chuyển vào thùng rác",
                                f"Chuyển {len(items)} mục vào thùng rác của Drive?\n"
                                "(Có thể khôi phục trong Thùng rác trên drive.google.com)") \
                != QMessageBox.StandardButton.Yes:
            return

        def job():
            for it in items:
                self.client.trash(it["id"])
        def done(_r):
            self.refresh()
            self.trashed.emit([(it["id"], it["name"]) for it in items])

        run_async(job, done, lambda m: QMessageBox.warning(self, "Lỗi", m))

    def copy_share_link(self):
        items = self.selected_items()
        if not items:
            folder = self.current_folder()
            if folder is None or folder[0] == "root":
                self.status.emit("Hãy chọn file/thư mục cần lấy link")
                return
            items = [{"id": folder[0], "name": folder[1]}]
        self.status.emit("Đang tạo link chia sẻ…")

        def job():
            return [self.client.share_link(it["id"]) for it in items]

        def ok(links):
            QApplication.clipboard().setText("\n".join(links))
            self.status.emit(f"✅ Đã copy {len(links)} link chia sẻ (ai có link đều xem được)")

        run_async(job, ok, lambda m: QMessageBox.warning(self, "Không lấy được link", m))

    def _context_menu(self, pos):
        m = QMenu(self)
        items = self.selected_items()
        if items:
            m.addAction("⬇  Tải về", self.download_selected)
            m.addAction("🔗  Lấy link chia sẻ (Ctrl+L)", self.copy_share_link)
            m.addAction("📋  Copy (Ctrl+C)", self.copy_items)
            if len(items) == 1:
                m.addAction("✏️  Đổi tên (F2)", self.rename_selected)
                if items[0].get("webViewLink"):
                    m.addAction("🌐  Mở trên trình duyệt", lambda: webbrowser.open(items[0]["webViewLink"]))
            m.addSeparator()
            m.addAction("🗑  Chuyển vào thùng rác (Delete)", self.trash_selected)
        else:
            m.addAction("📥  Dán để tải lên (Ctrl+V)", self.paste)
            m.addAction("📁  Thư mục mới", self.new_folder)
            m.addAction("⟳  Làm mới (F5)", self.refresh)
        m.exec(self.view.viewport().mapToGlobal(pos))
